"""Approval ticket core (tatai/core/approvals): state machine, races, expiry, withdrawal, restart
recovery, session allow rules, the auto_edit judgment, the remote cap, cleaning and notifications."""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tatai.core import approvals  # noqa: E402
from tatai.core.approvals import model, policy, rules  # noqa: E402
from tatai.core.approvals.store import ApprovalStore  # noqa: E402

ALL = list(model.DECISIONS)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class StoreTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / 'work'
        self.work.mkdir()
        self.real_work = os.path.realpath(self.work)
        self.clock = Clock()
        self.path = self.root / 'data' / 'approvals.json'
        self.store = self.make_store()
        self.answers = []

    def make_store(self, **kwargs):
        kwargs.setdefault('clock', self.clock)
        return ApprovalStore(self.path, **kwargs)

    def open(self, store=None, options=ALL, on_decide='default', **fields):
        values = dict(session_id='s1', turn_id='t1', endpoint='codex_cli', channel='codex_app_server',
                      kind='command', tool='commandExecution', title='python3 -c "print(42)"',
                      summary='运行 python', detail={'command': 'python3 -c "print(42)"', 'cwd': str(self.work)},
                      host_ref={'rpc_id': 7, 'method': 'item/commandExecution/requestApproval'})
        values.update(fields)
        callback = self.answers.append if on_decide == 'default' else on_decide
        return (store or self.store).open(options=options, on_decide=callback, **values)


class StateMachineTests(StoreTestBase):
    def test_every_decision_moves_pending_to_its_final_state_and_answers_the_host_once(self):
        expected = {
            'allow_once': ('approved', ''), 'allow_session': ('approved', ''),
            'deny': ('denied', model.DEFAULT_DENY_MESSAGE), 'deny_and_stop': ('denied', model.DEFAULT_DENY_MESSAGE),
            'deny_with_message': ('denied', '请改用 pytest'),
        }
        for decision, (state, host_message) in expected.items():
            with self.subTest(decision=decision):
                self.answers.clear()
                ticket = self.open()
                self.assertEqual(ticket['state'], 'pending')
                res = self.store.decide(ticket['id'], decision, message='请改用 pytest',
                                        decided_by={'via': 'local', 'device_id': None})
                self.assertTrue(res.ok)
                self.assertEqual(res.code, 'decided')
                self.assertTrue(res.delivered)
                self.assertEqual(res.ticket['state'], state)
                self.assertEqual(res.ticket['decision'], decision)
                self.assertEqual(res.ticket['decided_by']['via'], 'local')
                self.assertEqual(res.ticket['delivery'], 'sent')
                self.assertEqual(res.ticket['message'], '请改用 pytest' if decision == 'deny_with_message' else '')
                self.assertEqual(len(self.answers), 1)
                answer = self.answers[0]
                self.assertEqual((answer.decision, answer.message, answer.cause), (decision, host_message, 'user'))
                self.assertEqual(answer.ticket['host_ref']['rpc_id'], 7)
                # a final ticket never moves again
                self.assertEqual(self.store.decide(ticket['id'], 'deny').code, 'already_decided')
                self.assertFalse(self.store.supersede(ticket['id']))
                self.assertFalse(self.store.cancel(ticket['id'], 'x'))
                self.assertEqual(len(self.answers), 1)

    def test_withdrawal_cancellation_and_turn_close_do_not_answer_the_host(self):
        a, b, c, d = (self.open(turn_id=t) for t in ('t1', 't1', 't2', 't2'))
        self.assertTrue(self.store.supersede(a['id']))
        self.assertTrue(self.store.cancel(b['id'], '进程已退出'))
        self.assertEqual(self.store.close_turn('s1', 't2', reason='这一轮结束'), [c['id'], d['id']] if c['created_at'] <= d['created_at'] else [d['id'], c['id']])
        states = {t['id']: (t['state'], t['state_reason'], t['delivery']) for t in self.store.list()}
        self.assertEqual(states[a['id']], ('superseded', model.REASON_WITHDRAWN, 'none'))
        self.assertEqual(states[b['id']], ('cancelled', '进程已退出', 'none'))
        self.assertEqual(states[c['id']][0], 'superseded')
        self.assertEqual(self.answers, [])
        self.assertEqual(self.store.decide(a['id'], 'allow_once').code, 'closed')
        self.assertEqual(self.store.decide('apr_missing', 'allow_once').code, 'not_found')
        with self.assertRaises(ValueError):
            self.store.close_turn('s1', state='approved')

    def test_invalid_unoffered_and_messageless_decisions_are_refused_without_changing_state(self):
        ticket = self.open(options=['allow_once', 'deny', 'deny_with_message'])
        self.assertEqual(ticket['options'], ['allow_once', 'deny', 'deny_with_message'])
        self.assertEqual(self.store.decide(ticket['id'], 'approve').code, 'invalid_decision')
        self.assertEqual(self.store.decide(ticket['id'], 'allow_session').code, 'not_offered')
        self.assertEqual(self.store.decide(ticket['id'], 'deny_with_message', message='  \x1b[0m ').code,
                         'message_required')
        self.assertEqual(self.store.get(ticket['id'])['state'], 'pending')
        self.assertEqual(self.answers, [])

    def test_open_validates_its_input(self):
        with self.assertRaises(ValueError):
            self.open(options=[])
        with self.assertRaises(ValueError):
            self.open(options=['maybe'])
        with self.assertRaises(ValueError):
            self.open(session_id='')

    def test_queries_by_session_state_and_turn(self):
        a = self.open(session_id='s1')
        self.clock.now += 1
        b = self.open(session_id='s2', turn_id='t9')
        self.store.decide(a['id'], 'deny')
        self.assertEqual([t['id'] for t in self.store.list()], [b['id'], a['id']])
        self.assertEqual([t['id'] for t in self.store.list(session_id='s1')], [a['id']])
        self.assertEqual([t['id'] for t in self.store.pending()], [b['id']])
        self.assertEqual([t['id'] for t in self.store.list(state=['denied', 'approved'])], [a['id']])
        self.assertEqual([t['id'] for t in self.store.list(turn_id='t9')], [b['id']])
        self.assertNotIn('host_ref', self.store.get(b['id']))
        self.assertEqual(self.store.get(b['id'], include_host_ref=True)['host_ref']['rpc_id'], 7)

    def test_a_failing_host_callback_is_recorded_not_raised(self):
        def broken(_resolution):
            raise BrokenPipeError('pipe closed')
        ticket = self.open(on_decide=broken)
        res = self.store.decide(ticket['id'], 'allow_once')
        self.assertTrue(res.ok)
        self.assertFalse(res.delivered)
        self.assertEqual(res.ticket['delivery'], 'failed: pipe closed')
        no_host = self.open(on_decide=None)
        res = self.store.decide(no_host['id'], 'deny')
        self.assertEqual((res.ok, res.delivered, res.ticket['delivery']), (True, False, 'none'))

    def test_wait_returns_when_another_thread_decides(self):
        ticket = self.open()
        threading.Timer(0.2, lambda: self.store.decide(ticket['id'], 'allow_once')).start()
        t0 = time.monotonic()
        snap = self.store.wait(ticket['id'], timeout=5)
        self.assertEqual(snap['state'], 'approved')
        self.assertLess(time.monotonic() - t0, 3)
        other = self.open()
        self.assertEqual(self.store.wait(other['id'], timeout=0.1)['state'], 'pending')


class RaceTests(StoreTestBase):
    def test_concurrent_decisions_have_exactly_one_winner(self):
        for _ in range(20):
            self.answers.clear()
            ticket = self.open()
            barrier = threading.Barrier(12)
            results = []
            decisions = ['allow_once', 'deny', 'allow_session', 'deny_and_stop'] * 3

            def worker(decision):
                barrier.wait()
                results.append(self.store.decide(ticket['id'], decision, decided_by={'via': 'local'}))
            threads = [threading.Thread(target=worker, args=(d,)) for d in decisions]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            winners = [r for r in results if r.ok]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(self.answers), 1)
            self.assertEqual(self.answers[0].decision, winners[0].ticket['decision'])
            for loser in (r for r in results if not r.ok):
                self.assertEqual(loser.code, 'already_decided')
                self.assertEqual(loser.ticket['decision'], winners[0].ticket['decision'])

    def test_a_decision_racing_a_withdrawal_or_expiry_resolves_once(self):
        for _ in range(20):
            self.answers.clear()
            ticket = self.open()
            barrier = threading.Barrier(3)
            out = {}

            def decide():
                barrier.wait()
                out['decide'] = self.store.decide(ticket['id'], 'allow_once')

            def withdraw():
                barrier.wait()
                out['withdraw'] = self.store.supersede(ticket['id'])

            def expire():
                barrier.wait()
                out['expire'] = self.store.sweep(now=self.clock.now + 10 ** 6)
            threads = [threading.Thread(target=f) for f in (decide, withdraw, expire)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            final = self.store.get(ticket['id'])['state']
            wins = [out['decide'].ok, out['withdraw'], bool(out['expire'])]
            self.assertEqual(sum(wins), 1, (final, out))
            self.assertLessEqual(len(self.answers), 1)
            if final == 'superseded':
                self.assertEqual(self.answers, [])


class ExpiryTests(StoreTestBase):
    def test_default_ttl_is_sixty_minutes_and_can_be_set_per_endpoint(self):
        self.assertEqual(approvals.store.DEFAULT_TTL, 3600)
        ticket = self.open()
        self.assertEqual(ticket['expires_at'] - ticket['created_at'], 3600)
        store = self.make_store(ttl_by_endpoint={'claude_cli': 120, 'codex_cli': 0})
        self.assertEqual(store.ttl_for('claude_cli'), 120)
        self.assertEqual(store.ttl_for('codex_cli'), 3600)  # invalid values fall back to the default
        claude = self.open(store, endpoint='claude_cli')
        self.assertEqual(claude['expires_at'] - claude['created_at'], 120)
        custom = self.open(store, ttl=5)
        self.assertEqual(custom['expires_at'] - custom['created_at'], 5)

    def test_sweep_answers_deny_with_the_timeout_reason(self):
        ticket = self.open()
        self.clock.now += 3599
        self.assertEqual(self.store.sweep(), [])
        self.clock.now += 1
        self.assertEqual(self.store.sweep(), [ticket['id']])
        snap = self.store.get(ticket['id'])
        self.assertEqual((snap['state'], snap['decision'], snap['message']), ('expired', 'deny', '用户未在时限内处理'))
        self.assertEqual(snap['decided_by']['via'], 'system')
        self.assertEqual(snap['state_reason'], model.REASON_EXPIRED)
        self.assertEqual([(a.decision, a.message, a.cause) for a in self.answers], [('deny', '用户未在时限内处理', 'expired')])
        self.assertEqual(self.store.decide(ticket['id'], 'allow_once').code, 'expired')

    def test_a_late_decision_expires_the_ticket_instead(self):
        ticket = self.open(options=['allow_once', 'deny_and_stop'])
        self.clock.now += 4000
        res = self.store.decide(ticket['id'], 'allow_once')
        self.assertEqual((res.ok, res.code, res.ticket['state']), (False, 'expired', 'expired'))
        # no plain deny offered: the expiry stops the turn instead
        self.assertEqual(self.answers[0].decision, 'deny_and_stop')

    def test_queries_expire_lazily_and_the_sweeper_thread_expires_in_the_background(self):
        ticket = self.open()
        self.clock.now += 3600
        self.assertEqual(self.store.get(ticket['id'])['state'], 'expired')

        store = self.make_store()
        second = self.open(store)
        self.clock.now += 3600
        store.start_sweeper(interval=0.05)
        self.addCleanup(store.close)
        self.assertEqual(store.wait(second['id'], timeout=5)['state'], 'expired')


class PersistenceTests(StoreTestBase):
    def test_metadata_is_saved_atomically_with_owner_only_permissions_and_without_details(self):
        ticket = self.open(detail={'command': 'echo secret-diff', 'cwd': str(self.work),
                                   'files': [{'path': 'a.txt', 'change': 'add', 'diff': 'LARGE DIFF'}]},
                           remember=[{'type': 'command', 'tool': 'x', 'command': 'y', 'cwd': '/'}])
        data = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(data['version'], 1)
        saved = data['tickets'][0]
        self.assertEqual(saved['id'], ticket['id'])
        for field in model.Ticket.META_FIELDS:
            self.assertIn(field, saved)
        self.assertNotIn('detail', saved)
        self.assertNotIn('host_ref', saved)
        self.assertNotIn('remember', saved)
        self.assertNotIn('LARGE DIFF', self.path.read_text(encoding='utf-8'))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ['approvals.json'])

    def test_restart_cancels_pending_tickets_and_keeps_the_history(self):
        pending = self.open()
        done = self.open()
        self.store.decide(done['id'], 'allow_once', decided_by={'via': 'feishu', 'device_id': 'ou_x'})
        resumable = self.open(resumable=True, channel='claude_defer', endpoint='claude_cli')

        events = []
        restarted = self.make_store()
        restarted.subscribe(events.append)
        snaps = {t['id']: t for t in restarted.list()}
        self.assertEqual(snaps[pending['id']]['state'], 'cancelled')
        self.assertEqual(snaps[pending['id']]['state_reason'], '看板重启，请重新发起')
        self.assertEqual(snaps[done['id']]['state'], 'approved')
        self.assertEqual(snaps[done['id']]['decided_by']['via'], 'feishu')
        self.assertEqual(snaps[done['id']]['title'], 'python3 -c "print(42)"')
        self.assertEqual(snaps[pending['id']]['detail']['command'], '')  # details were memory only
        # resumable tickets (Claude defer, not used in v1.0) stay pending until a runner reattaches
        self.assertEqual(snaps[resumable['id']]['state'], 'pending')
        answers = []
        self.assertTrue(restarted.reattach(resumable['id'], answers.append))
        self.assertTrue(restarted.decide(resumable['id'], 'allow_once').ok)
        self.assertEqual(len(answers), 1)
        self.assertFalse(restarted.reattach(pending['id'], answers.append))
        # the cancellation is saved too
        third = self.make_store()
        self.assertEqual(third.get(pending['id'])['state'], 'cancelled')

    def test_retention_and_record_limit_prune_finished_tickets_only(self):
        store = self.make_store(max_records=3, retention_seconds=100)
        old = self.open(store)
        store.decide(old['id'], 'deny')
        self.clock.now += 101
        keep_pending = self.open(store)
        recent = []
        for _ in range(4):
            t = self.open(store)
            store.decide(t['id'], 'allow_once')
            recent.append(t['id'])
            self.clock.now += 1
        self.open(store)  # any write prunes
        ids = {t['id'] for t in store.list()}
        self.assertNotIn(old['id'], ids)  # past retention
        self.assertNotIn(recent[0], ids)  # beyond max_records
        self.assertTrue(set(recent[1:]) <= ids)
        self.assertIn(keep_pending['id'], ids)
        saved = {t['id'] for t in json.loads(self.path.read_text(encoding='utf-8'))['tickets']}
        self.assertEqual(saved, ids)

    def test_a_corrupt_file_is_moved_aside_and_memory_only_stores_work(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{not json', encoding='utf-8')
        store = self.make_store()
        self.assertIsNotNone(store.load_error)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list(self.path.parent.glob('approvals.json.corrupt-*'))), 1)
        self.open(store)
        self.assertTrue(self.path.is_file())

        memory = ApprovalStore(None, clock=self.clock)
        ticket = self.open(memory)
        self.assertTrue(memory.decide(ticket['id'], 'deny').ok)

    def test_write_failures_are_recorded_not_raised(self):
        blocker = self.root / 'file-not-dir'
        blocker.write_text('x', encoding='utf-8')
        store = ApprovalStore(blocker / 'approvals.json', clock=self.clock)
        ticket = self.open(store)
        self.assertIsNotNone(store.persist_error)
        self.assertTrue(store.decide(ticket['id'], 'allow_once').ok)


class SessionRuleTests(StoreTestBase):
    def command_request(self, command='python3 -c "print(42)"', cwd=None, **extra):
        request = {'session_id': 's1', 'endpoint': 'codex_cli', 'kind': 'command', 'tool': 'commandExecution',
                   'detail': {'command': command, 'cwd': str(cwd or self.work)}}
        request.update(extra)
        return request

    def test_allow_session_adds_the_rule_and_matching_requests_skip_the_ticket(self):
        request = self.command_request()
        remember = rules.rule_for_request(request)
        self.assertEqual(remember, [{'type': 'command', 'tool': 'commandExecution',
                                     'command': 'python3 -c "print(42)"', 'cwd': self.real_work}])
        self.assertIsNone(self.store.auto_resolve(request))
        ticket = self.open(remember=remember)
        self.store.decide(ticket['id'], 'allow_session')
        hit = self.store.auto_resolve(request)
        self.assertEqual(hit['cause'], 'session_rule')
        # the same directory through a symlink is the same directory
        link = self.root / 'link'
        link.symlink_to(self.work, target_is_directory=True)
        self.assertIsNotNone(self.store.auto_resolve(self.command_request(cwd=link)))
        self.assertIsNotNone(self.store.auto_resolve(self.command_request(command='  python3 -c "print(42)" ')))

    def test_rules_stay_conservative(self):
        ticket = self.open(remember=rules.rule_for_request(self.command_request()))
        self.store.decide(ticket['id'], 'allow_session')
        other = self.root / 'other'
        other.mkdir()
        misses = {
            'another command': self.command_request('python3 -c "print(43)"'),
            'extra argument': self.command_request('python3 -c "print(42)" && rm -rf /'),
            'another cwd': self.command_request(cwd=other),
            'no cwd': dict(self.command_request(), detail={'command': 'python3 -c "print(42)"'}),
            'another tool': self.command_request(tool='shell'),
            'another kind': self.command_request(kind='network'),
            'another session': self.command_request(session_id='s2'),
            'another endpoint': self.command_request(endpoint='antigravity_cli'),
        }
        for label, request in misses.items():
            with self.subTest(label):
                self.assertIsNone(self.store.auto_resolve(request))

    def test_no_rule_without_enough_information_and_allow_once_adds_nothing(self):
        self.assertEqual(rules.rule_for_request({'tool': 'x', 'kind': 'command', 'detail': {'command': 'ls'}}), [])
        self.assertEqual(rules.rule_for_request({'tool': 'x', 'kind': 'other', 'detail': {}}), [])
        self.assertEqual(rules.rule_for_request({'kind': 'command', 'detail': {'command': 'ls', 'cwd': '/'}}), [])
        self.assertEqual(rules.rule_for_request({'tool': 'w', 'kind': 'file_change',
                                                 'detail': {'files': [{'path': 'rel.txt'}]}}), [])
        ticket = self.open(remember=rules.rule_for_request(self.command_request()))
        self.store.decide(ticket['id'], 'allow_once')
        self.assertIsNone(self.store.auto_resolve(self.command_request()))
        no_rule = self.open(remember=[])
        self.store.decide(no_rule['id'], 'allow_session')
        self.assertEqual(self.store.rules.list('s1'), [])

    def test_path_rules_cover_only_the_remembered_files(self):
        target = os.path.join(self.real_work, 'a.txt')
        request = {'session_id': 's1', 'endpoint': 'codex_cli', 'kind': 'file_change', 'tool': 'fileChange',
                   'detail': {'cwd': str(self.work), 'files': [{'path': 'a.txt', 'change': 'update'}]}}
        remember = rules.rule_for_request(request)
        self.assertEqual(remember, [{'type': 'paths', 'tool': 'fileChange', 'paths': [target]}])
        self.store.rules.add('s1', remember, endpoint='codex_cli')
        self.assertIsNotNone(self.store.auto_resolve(request))
        both = dict(request, detail={'cwd': str(self.work), 'files': [{'path': 'a.txt'}, {'path': 'b.txt'}]})
        self.assertIsNone(self.store.auto_resolve(both))
        moved = dict(request, detail={'cwd': str(self.work), 'files': [{'path': 'a.txt', 'move_path': '/tmp/x'}]})
        self.assertIsNone(self.store.auto_resolve(moved))

    def test_claude_suggestions_translate_only_exact_bash_rules_and_accept_edits(self):
        suggestions = [
            {'type': 'addRules', 'behavior': 'allow', 'destination': 'localSettings',
             'rules': [{'toolName': 'Bash', 'ruleContent': 'python3 -c "print(42)"'},
                       {'toolName': 'Bash', 'ruleContent': 'npm test:*'},
                       {'toolName': 'WebFetch', 'ruleContent': 'domain:example.com'},
                       {'toolName': 'Bash'}]},
            {'type': 'addRules', 'behavior': 'deny', 'rules': [{'toolName': 'Bash', 'ruleContent': 'ls'}]},
            {'type': 'setMode', 'mode': 'acceptEdits', 'destination': 'session'},
            {'type': 'setMode', 'mode': 'bypassPermissions'},
            {'type': 'addDirectories', 'directories': ['/']},
        ]
        derived = rules.rules_from_claude_suggestions(suggestions, cwd=str(self.work))
        self.assertEqual(derived, [
            {'type': 'command', 'tool': 'Bash', 'command': 'python3 -c "print(42)"', 'cwd': self.real_work},
            {'type': 'edits_in_workspace', 'tools': list(rules.CLAUDE_EDIT_TOOLS), 'roots': [self.real_work]},
        ])
        self.store.rules.add('s1', derived, endpoint='claude_cli')
        edit = {'session_id': 's1', 'endpoint': 'claude_cli', 'kind': 'file_change', 'tool': 'Write',
                'detail': {'cwd': str(self.work), 'files': [{'path': os.path.join(str(self.work), 'n.txt')}]}}
        self.assertEqual(self.store.auto_resolve(edit)['rule']['type'], 'edits_in_workspace')
        outside = dict(edit, detail={'cwd': str(self.work), 'files': [{'path': str(self.root / 'x.txt')}]})
        self.assertIsNone(self.store.auto_resolve(outside))
        self.assertIsNone(self.store.auto_resolve(dict(edit, tool='Bash')))

    def test_rules_live_in_memory_per_session_only(self):
        ticket = self.open(remember=rules.rule_for_request(self.command_request()))
        self.store.decide(ticket['id'], 'allow_session')
        self.assertEqual(len(self.store.rules.list('s1')), 1)
        saved = json.loads(self.path.read_text(encoding='utf-8'))['tickets']
        self.assertTrue(all('remember' not in t for t in saved))
        restarted = self.make_store()
        self.assertIsNone(restarted.auto_resolve(self.command_request()))
        self.store.rules.clear('s1')
        self.assertIsNone(self.store.auto_resolve(self.command_request()))
        self.assertEqual(self.store.rules.add('s1', [{'type': 'bogus'}, {'type': 'command', 'tool': 'x'}]), 0)


class AutoEditTests(StoreTestBase):
    def change(self, *paths, cwd='work', kind='file_change'):
        detail = {'files': [{'path': p, 'change': 'update'} for p in paths]}
        if cwd:
            detail['cwd'] = str(self.work) if cwd == 'work' else cwd
        return {'kind': kind, 'detail': detail}

    def test_changes_inside_the_workspace_are_approved(self):
        roots = [str(self.work)]
        (self.work / 'src').mkdir()
        self.assertTrue(rules.auto_edit_allows(self.change(os.path.join(str(self.work), 'a.txt')), roots))
        self.assertTrue(rules.auto_edit_allows(self.change('src/new.py'), roots))  # relative to cwd
        self.assertTrue(rules.auto_edit_allows(self.change('src/../b.txt'), roots))  # .. that stays inside
        self.assertTrue(rules.auto_edit_allows(self.change(os.path.join(self.real_work, 'deep/new/file.txt')), roots))

    def test_everything_else_goes_to_a_human(self):
        roots = [str(self.work)]
        outside = self.root / 'outside'
        outside.mkdir()
        (self.work / 'escape').symlink_to(outside, target_is_directory=True)
        (self.work / 'bad-file').symlink_to(outside / 'target.txt')
        cases = {
            'outside': self.change(str(outside / 'a.txt')),
            'dotdot escape': self.change('../outside/a.txt'),
            'absolute dotdot escape': self.change(os.path.join(str(self.work), '..', 'outside', 'a.txt')),
            'symlinked directory pointing out': self.change('escape/a.txt'),
            'symlinked file pointing out': self.change('bad-file'),
            'relative without cwd': self.change('a.txt', cwd=None),
            'the workspace itself': self.change(str(self.work)),
            'git internals': self.change('.git/config'),
            'host settings': self.change('.claude/settings.local.json'),
            'a command': self.change('a.txt', kind='command'),
            'no paths': self.change(),
            'one of several outside': self.change('a.txt', str(outside / 'b.txt')),
            'empty path': self.change(''),
            'nul byte': self.change('a\x00.txt'),
        }
        for label, request in cases.items():
            with self.subTest(label):
                self.assertFalse(rules.auto_edit_allows(request, roots))
        moved = {'kind': 'file_change', 'detail': {'cwd': str(self.work),
                                                   'files': [{'path': 'a.txt', 'move_path': str(outside / 'a.txt')}]}}
        self.assertFalse(rules.auto_edit_allows(moved, roots))
        self.assertFalse(rules.auto_edit_allows(self.change('a.txt'), []))

    def test_a_workspace_given_through_a_symlink_still_matches_real_paths(self):
        link = self.root / 'ws-link'
        link.symlink_to(self.work, target_is_directory=True)
        self.assertTrue(rules.auto_edit_allows(self.change(os.path.join(self.real_work, 'a.txt')), [str(link)]))
        self.assertTrue(rules.auto_edit_allows(self.change(str(link / 'a.txt')), [str(self.work)]))

    def test_store_applies_auto_edit_only_when_asked_and_only_in_that_tier(self):
        request = dict(self.change('a.txt'), session_id='s1', endpoint='codex_cli', tool='fileChange')
        roots = [str(self.work)]
        self.assertEqual(self.store.auto_resolve(request, tier='auto_edit', workspace_roots=roots,
                                                 board_auto_edit=True), {'cause': 'auto_edit'})
        self.assertIsNone(self.store.auto_resolve(request, tier='auto_edit', workspace_roots=roots))
        self.assertIsNone(self.store.auto_resolve(request, tier='ask', workspace_roots=roots, board_auto_edit=True))
        command = dict(request, kind='command', detail={'command': 'touch a.txt', 'cwd': str(self.work)})
        self.assertIsNone(self.store.auto_resolve(command, tier='auto_edit', workspace_roots=roots,
                                                  board_auto_edit=True))


class RemoteCapTests(StoreTestBase):
    DENY_ONLY = ['deny', 'deny_with_message', 'deny_and_stop']

    def test_policy_table(self):
        cases = [
            ('ask', None, 'remote', ALL),
            ('turbo', None, 'feishu', ALL),
            ('ask', 'ask', 'remote', ALL),
            ('auto_edit', 'ask', 'remote', self.DENY_ONLY),
            ('turbo', 'auto_edit', 'feishu', self.DENY_ONLY),
            ('turbo', 'turbo', 'remote', ALL),
            ('ask', 'deny_only', 'remote', self.DENY_ONLY),
            ('auto_edit', 'ask', 'local', ALL),
            ('turbo', 'deny_only', 'system', ALL),
            ('auto_edit', 'ask', 'somewhere', self.DENY_ONLY),  # unknown source = remote
            ('ask', 'nonsense-cap', 'remote', self.DENY_ONLY),  # unknown cap fails closed
            ('host', 'auto_edit', 'remote', self.DENY_ONLY),  # unknown tier counts as the loosest
        ]
        for tier, cap, via, expected in cases:
            with self.subTest(tier=tier, cap=cap, via=via):
                self.assertEqual(policy.allowed_decisions(tier, cap, via), expected)
        self.assertEqual(policy.allowed_decisions('turbo', 'ask', 'remote', ['allow_once', 'deny']), ['deny'])

    def test_store_enforces_the_policy_and_filters_card_buttons(self):
        tiers = {'codex_cli': 'auto_edit'}
        cap = ['ask']
        store = self.make_store(policy=policy.make_store_policy(lambda t: tiers.get(t['endpoint']), lambda: cap[0]))
        ticket = self.open(store)
        self.assertEqual(store.options_for(ticket['id'], {'via': 'remote'}), self.DENY_ONLY)
        self.assertEqual(store.options_for(ticket['id'], {'via': 'local'}), ALL)
        res = store.decide(ticket['id'], 'allow_once', decided_by={'via': 'remote', 'device_id': 'phone-1'})
        self.assertEqual((res.ok, res.code), (False, 'forbidden'))
        self.assertEqual(store.get(ticket['id'])['state'], 'pending')
        cap[0] = 'turbo'  # settings are read at decision time
        res = store.decide(ticket['id'], 'allow_once', decided_by={'via': 'remote', 'device_id': 'phone-1'})
        self.assertTrue(res.ok)
        self.assertEqual(res.ticket['decided_by']['device_id'], 'phone-1')
        self.assertEqual(store.options_for(ticket['id'], {'via': 'local'}), [])

    def test_a_broken_policy_fails_closed(self):
        def broken(_ticket, _by):
            raise RuntimeError('settings unavailable')
        store = self.make_store(policy=broken)
        ticket = self.open(store)
        self.assertEqual(store.decide(ticket['id'], 'allow_once').code, 'forbidden')
        self.assertTrue(store.decide(ticket['id'], 'deny').ok)


class CleaningTests(StoreTestBase):
    def test_escape_sequences_controls_and_bidi_overrides_are_removed(self):
        dirty = '\x1b[31mred\x1b[0m \x1b]0;title\x07ok\x1b]8;;http://x\x1b\\link \x9b1mc1\x07\x00‮evil⁦ a\r\nb\rc\td'
        self.assertEqual(model.clean_text(dirty, 500), 'red oklink c1evil a\nb\nc\td')
        self.assertEqual(model.clean_line('a\n  b\tc', 50), 'a b c')
        self.assertEqual(model.clean_text(None, 10), '')
        self.assertEqual(model.clean_text({'b': 1, 'a': [1]}, 100), '{"a": [1], "b": 1}')

    def test_fields_are_cut_to_their_limits(self):
        long = 'x' * 50000
        ticket = self.open(title=long, summary=long, tool=long, risk={'reason': long, 'reason_type': long,
                                                                       'flags': [long] * 40},
                           detail={'command': long, 'cwd': long, 'raw': {'k': long},
                                   'actions': [{'type': 'read', 'command': long, 'path': long}] * 80,
                                   'files': [{'path': long, 'change': 'weird', 'diff': long, 'new_text': long}] * 70})
        self.assertEqual(len(ticket['title']), model.LIMITS['title'])
        self.assertTrue(ticket['title'].endswith('…'))
        self.assertEqual(len(ticket['summary']), model.LIMITS['summary'])
        self.assertEqual(len(ticket['tool']), model.LIMITS['tool'])
        self.assertEqual(len(ticket['risk']['reason']), model.LIMITS['reason'])
        self.assertEqual(len(ticket['risk']['flags']), model.MAX_FLAGS)
        detail = ticket['detail']
        self.assertEqual(len(detail['command']), model.LIMITS['command'])
        self.assertEqual(len(detail['raw']), model.LIMITS['raw'])
        self.assertEqual(len(detail['actions']), model.MAX_ACTIONS)
        self.assertEqual(len(detail['files']), model.MAX_FILES)
        self.assertEqual(detail['files_truncated'], 20)
        self.assertEqual(detail['files'][0]['change'], 'update')
        self.assertEqual(len(detail['files'][0]['diff']), model.LIMITS['diff'])
        res = self.store.decide(ticket['id'], 'deny_with_message', message=long)
        self.assertEqual(len(res.ticket['message']), model.LIMITS['message'])

    def test_unknown_vocabulary_is_normalized_and_titles_fall_back(self):
        ticket = self.open(endpoint='vim', channel='carrier-pigeon', kind='nuke', title='',
                           detail={'command': 'make \x1b[1mall\x1b[0m', 'cwd': '/w'})
        self.assertEqual((ticket['endpoint'], ticket['channel'], ticket['kind']), ('unknown', 'unknown', 'other'))
        self.assertEqual(ticket['title'], 'make all')
        by_file = self.open(title=None, detail={'files': [{'path': '/w/a.txt', 'change': 'add'}]})
        self.assertEqual(by_file['title'], '/w/a.txt')
        bare = self.open(title='', tool='write_file', detail={})
        self.assertEqual(bare['title'], 'write_file')
        self.assertEqual(self.open(title='', tool='', detail={})['title'], '权限请求')
        ordered = self.open(options=['deny', 'allow_once', 'deny', 'bogus'])
        self.assertEqual(ordered['options'], ['allow_once', 'deny'])


class NotificationTests(StoreTestBase):
    def test_subscribers_see_creation_and_every_change_in_order(self):
        events = []
        unsubscribe = self.store.subscribe(events.append)

        def broken(_event):
            raise RuntimeError('subscriber bug')
        self.store.subscribe(broken)
        a = self.open()
        b = self.open()
        self.store.decide(a['id'], 'allow_once')
        self.store.supersede(b['id'])
        c = self.open(ttl=1)
        self.clock.now += 2
        self.store.sweep()
        self.assertEqual([(e['type'], e['ticket']['id'], e['ticket']['state']) for e in events], [
            ('approval.created', a['id'], 'pending'), ('approval.created', b['id'], 'pending'),
            ('approval.updated', a['id'], 'approved'), ('approval.updated', b['id'], 'superseded'),
            ('approval.created', c['id'], 'pending'), ('approval.updated', c['id'], 'expired'),
        ])
        seqs = [e['seq'] for e in events]
        self.assertEqual(seqs, sorted(seqs))
        self.assertTrue(all('host_ref' not in e['ticket'] for e in events))
        self.assertEqual(events[2]['ticket']['delivery'], 'sent')  # notified after the host answer
        unsubscribe()
        self.open()
        self.assertEqual(len(events), 6)

    def test_failed_decisions_do_not_notify(self):
        events = []
        ticket = self.open()
        self.store.subscribe(events.append)
        self.store.decide(ticket['id'], 'bogus')
        self.store.decide('apr_none', 'deny')
        self.assertEqual(events, [])


class ExternalApprovalTests(StoreTestBase):
    def external(self, **fields):
        values = dict(session_id='s1', endpoint=model.ENDPOINT_EXTERNAL,
                      channel=model.CHANNEL_EXTERNAL, kind=model.KIND_EXTERNAL)
        values.update(fields)
        return self.store.open(**values)

    def test_metadata_and_custom_options_survive_restart_and_decision(self):
        metadata = {'action_id': 'a1', 'fingerprint': 'f' * 5000, 'version': 7,
                    'short_id': 'abc', 'platform': 'personalai', 'nested': {'任意': [1, False, None]}}
        options = [{'action': 'send:now', 'text': '发送', 'style': 'primary', 'description': '外发'}, 'cancel']
        ticket = self.external(metadata=metadata, options=options)
        metadata['nested']['任意'].append('mutated')
        restored = self.make_store()
        loaded = restored.get(ticket['id'])
        self.assertEqual(loaded['metadata'], ticket['metadata'])
        self.assertEqual(loaded['options'], ticket['options'])
        self.assertEqual(loaded['state'], model.PENDING)
        res = restored.decide(ticket['id'], 'send:now', decided_by={'via': 'local', 'principal': 'local_browser'})
        self.assertTrue(res.ok)
        self.assertTrue(res.delivered)
        self.assertEqual((res.ticket['state'], res.ticket['delivery']), ('decided', 'recorded'))
        again = self.make_store().get(ticket['id'])
        self.assertEqual(again, res.ticket)
        denied = restored.decide(ticket['id'], 'cancel', decided_by={'principal': 'other'})
        self.assertEqual(denied.code, 'already_decided')
        self.assertEqual(denied.ticket, res.ticket)

    def test_identity_is_required_and_device_only_is_accepted(self):
        ticket = self.external()
        for identity in (None, {}, {'via': 'local'}, {'principal': '  ', 'device_id': ''}):
            with self.subTest(identity=identity):
                res = self.store.decide(ticket['id'], 'confirm', decided_by=identity)
                self.assertEqual(res.code, 'forbidden')
                self.assertEqual(res.ticket['state'], 'pending')
        self.assertEqual(self.store.decide(ticket['id'], 'unknown', decided_by={'principal': 'p'}).code,
                         'not_offered')
        res = self.store.decide(ticket['id'], 'confirm', decided_by={'via': 'remote', 'device_id': 'phone'})
        self.assertTrue(res.ok)
        self.assertEqual(res.ticket['decided_by']['device_id'], 'phone')

    def test_expiry_never_records_a_business_decision_and_is_immutable(self):
        ticket = self.external(ttl=2)
        self.clock.now += 2
        expired = self.store.decide(ticket['id'], 'confirm', decided_by={'principal': 'p'})
        self.assertEqual(expired.code, 'expired')
        self.assertIsNone(expired.ticket['decision'])
        self.assertEqual(expired.ticket['decided_by']['principal'], 'system')
        self.clock.now += 1
        again = self.store.decide(ticket['id'], 'cancel', decided_by={'principal': 'other'})
        self.assertEqual(again.code, 'expired')
        self.assertEqual(again.ticket, expired.ticket)

    def test_host_turn_rules_and_remote_cap_are_isolated(self):
        external = self.external(options=['allow_session', 'cancel'], remember=[{'kind': 'command', 'command': 'pwd'}])
        host = self.open()
        self.assertEqual(self.store.close_turn('s1'), [host['id']])
        self.assertEqual(self.store.get(external['id'])['state'], 'pending')
        self.store.policy = policy.make_store_policy(lambda _: self.fail('host tier must not be read'),
                                                     lambda: self.fail('remote cap must not be read'))
        self.assertEqual(self.store.options_for(external['id'], {'via': 'remote'}), ['allow_session', 'cancel'])
        from unittest.mock import patch
        with patch.object(self.store.rules, 'add') as add, patch.object(self.store.rules, 'match') as match:
            self.assertIsNone(self.store.auto_resolve(external, tier=policy.AUTO_EDIT, board_auto_edit=True))
            self.assertTrue(self.store.decide(external['id'], 'allow_session',
                                             decided_by={'via': 'remote', 'principal': 'owner'}).ok)
            add.assert_not_called()
            match.assert_not_called()

    def test_option_validation_defaults_aliases_deduplication_and_limit(self):
        self.assertEqual(model.option_ids(model.clean_external_options(None)), ['confirm', 'cancel'])
        options = model.clean_external_options([{'value': 'yes', 'title': '是'}, {'decision': 'yes'},
                                                {'key': 'no', 'name': '否'}, 'safe', 'bad id', {'id': '../bad'}])
        self.assertEqual(model.option_ids(options), ['yes', 'no', 'safe'])
        self.assertEqual(options[0]['label'], '是')
        self.assertEqual(len(model.clean_external_options(['o%d' % i for i in range(20)])), 12)
        for invalid in ([], {}, 'confirm', [None, {'id': 'bad id'}]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.external(options=invalid)

    def test_feishu_ignores_external_events(self):
        from tatai.integrations.feishu.service import FeishuService
        from unittest.mock import Mock
        service = Mock()
        FeishuService._on_approval_event(service, {'type': 'approval.created', 'ticket': self.external()})
        FeishuService._on_approval_event(service, {'type': 'approval.updated', 'ticket': self.external()})
        service._submit_work.assert_not_called()


class ExternalApprovalHandlerTests(StoreTestBase):
    def setUp(self):
        super().setUp()
        from types import SimpleNamespace
        from unittest.mock import patch
        from tatai.web.handlers.permissions import PermissionHandlers
        from tatai.web.auth import Principal

        class TestHandler(PermissionHandlers):
            def current_principal(inner):
                return inner.principal

            def read_browser_json(inner, limit):
                if inner.origin_error:
                    raise PermissionError('origin')
                return inner.payload

            def send_json(inner, status, body):
                inner.response = (status, body)

        self.handler = TestHandler()
        self.handler.server = SimpleNamespace(approvals=self.store, remote_status=lambda: {'agent_id': 'local-id'})
        self.handler.principal = Principal(kind='local_tool', authenticated=True, is_local=True, via='local')
        self.handler.payload = {'session_id': 's1', 'metadata': {'fingerprint': 'f', 'version': 1}}
        self.handler.origin_error = False
        self.bump = patch('tatai.web.handlers.permissions._bump_board_events').start()
        self.addCleanup(patch.stopall)

    def test_create_requires_authentication_and_refuses_readonly_guest(self):
        from tatai.web.auth import Principal, resolve_principal
        for headers in ({}, {'X-Board-Token': 'wrong'}):
            self.handler.principal, _ = resolve_principal(headers, board_token='valid', enforce=True)
            self.handler.handle_post_approval_create()
            self.assertEqual(self.handler.response[0], 401)
        self.handler.principal = Principal(kind='share_guest', authenticated=True, is_local=False, via='share')
        self.handler.handle_post_approval_create()
        self.assertEqual(self.handler.response[0], 403)
        self.assertEqual(self.store.list(), [])

    def test_valid_board_token_creates_then_decides_and_reads_identity(self):
        from tatai.web.auth import resolve_principal
        self.handler.principal, _ = resolve_principal({'X-Board-Token': 'valid'}, board_token='valid', enforce=True)
        self.handler.handle_post_approval_create()
        status, body = self.handler.response
        self.assertEqual(status, 201)
        self.assertEqual(body['ticket_id'], body['ticket']['id'])
        self.assertEqual(body['ticket']['metadata'], self.handler.payload['metadata'])
        self.assertEqual(body['ticket']['actions'], ['confirm', 'cancel'])
        self.handler.payload = {'decision': 'confirm'}
        self.handler.handle_post_approval_decide(body['ticket_id'])
        self.assertEqual(self.handler.response[0], 200)
        self.assertTrue(self.handler.response[1]['delivered'])
        self.handler.handle_get_approval_detail(body['ticket_id'])
        ticket = self.handler.response[1]
        self.assertEqual(ticket['decided_by']['principal'], 'local_tool')
        self.assertEqual(ticket['decided_by']['device_id'], 'local-id')
        self.handler.handle_post_approval_decide(body['ticket_id'])
        self.assertEqual(self.handler.response[0], 409)
        self.assertGreaterEqual(self.bump.call_count, 2)

    def test_create_rejects_bad_payload_and_origin(self):
        for fields in ({'session_id': ''}, {'session_id': 'bad id'}, {'session_id': 'x\x00'},
                       {'title': 1}, {'summary': None}, {'metadata': []}, {'metadata': {'n': float('nan')}},
                       {'options': []}, {'options': None}, {'expires_sec': True}, {'expires_sec': 0},
                       {'expires_sec': float('inf')}, {'expires_sec': 604801}):
            with self.subTest(fields=fields):
                self.handler.payload = {'session_id': 's1', **fields}
                self.handler.handle_post_approval_create()
                self.assertEqual(self.handler.response[0], 400)
        self.handler.origin_error = True
        self.handler.handle_post_approval_create()
        self.assertEqual(self.handler.response[0], 403)

    def test_decision_identity_for_browser_remote_legacy_and_unknown(self):
        from tatai.web.auth import Principal
        for kind, local, authenticated, expected in (
                ('browser', True, True, 'local_browser'), ('legacy', True, False, 'local_browser'),
                ('remote_device', False, True, 'remote_device:phone'), ('share_guest', False, True, None)):
            self.handler.principal = Principal(kind=kind, is_local=local, authenticated=authenticated,
                                               via='local' if local else 'remote', device_id='phone')
            self.assertEqual(self.handler._principal_decided_by()['principal'], expected)
        self.handler.principal = Principal(kind='unauthenticated', is_local=False, authenticated=False, via='remote')
        self.handler.handle_post_approval_decide('missing')
        self.assertEqual(self.handler.response[0], 401)


if __name__ == '__main__':
    unittest.main()
