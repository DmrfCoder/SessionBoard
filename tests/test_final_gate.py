"""Cold gate routing, isolation, and structured verdict contract."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import final_gate, teams


def passing_verdict():
    return dict(verdict='PASS', summary='各项通过', hard_issues=[], item_updates=[])


class FinalGateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = teams.daily_dev_preset()

    def test_gate_trigger(self):
        run = final_gate.should_run_final_gate
        pending = [{'required': True, 'status': 'pending'}]
        self.assertFalse(run(self.cfg, {}))
        self.assertFalse(run(self.cfg, {'acceptance_items': pending}))
        self.assertTrue(run(self.cfg, {'acceptance_items': pending, 'claims_completion': True}))
        self.assertTrue(run(self.cfg, {'acceptance_items': pending, 'explicit_closing_request': True}))
        self.assertFalse(run(self.cfg, {'pure_query': True, 'acceptance_items': pending}))
        self.assertTrue(run(self.cfg, {'pure_query': True, 'claims_completion': True, 'acceptance_items': pending}))
        self.assertTrue(run(self.cfg, {'executed_roles': ['ops']}))
        self.assertTrue(run(self.cfg, {'workspace_changed': True}))
        self.assertTrue(run(self.cfg, {'changed_files': ['main.py']}))
        self.assertFalse(run(self.cfg, {'turn_read_only': True, 'executed_roles': ['ops']}))
        self.cfg['final_gate']['enabled'] = False
        self.assertFalse(run(self.cfg, {'executed_roles': ['ops']}))

    def test_normalize_config(self):
        self.assertEqual(teams.normalize_final_gate(None), teams.DEFAULT_FINAL_GATE)
        self.assertEqual(teams.normalize_final_gate({
            'enabled': 'false', 'host': 'unknown', 'harness': 'app', 'model': 'm' * 140,
            'effort': 'medium', 'max_rejections': True,
        }), dict(teams.DEFAULT_FINAL_GATE, model='m' * 120))
        self.assertEqual(teams.normalize_final_gate({'max_rejections': 9})['max_rejections'], 3)
        self.assertEqual(teams.normalize_final_gate({'max_rejections': -1})['max_rejections'], 0)

    def test_heterogeneous_routing_and_untrusted_claude(self):
        self.assertEqual(final_gate.resolve_gate_target(self.cfg, '/workspace')['model'], 'gpt-6.2-sol')
        self.cfg['roles'][0]['host'] = 'codex'
        with patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude') as claude, \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=False) as trusted, \
             patch.object(final_gate.claude_launch, 'ensure_trusted_folder') as trust:
            actual = final_gate.resolve_gate_target(self.cfg, '/workspace')
            self.assertEqual(actual['host'], 'codex')
            self.assertTrue(actual['same_family_fallback'])
            trusted.assert_called_once_with('/workspace')
            trust.assert_not_called()
            trusted.return_value = True
            self.assertEqual(final_gate.resolve_gate_target(self.cfg, '/workspace')['host'], 'claude')
            claude.return_value = None
            trusted.reset_mock()
            self.assertTrue(final_gate.resolve_gate_target(self.cfg, '/workspace')['same_family_fallback'])
            trusted.assert_not_called()
        self.cfg['final_gate'].update(host='claude', model='sonnet', effort='high')
        actual = final_gate.resolve_gate_target(self.cfg, '/workspace')
        self.assertEqual((actual['host'], actual['model'], actual['effort']), ('claude', 'sonnet', 'high'))

    def test_codex_reads_structured_output_with_isolated_environment(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        found = []

        def execute(cmd, *, cwd, env, prompt, **kwargs):
            self.assertIn('--ephemeral', cmd)
            self.assertEqual(cmd[cmd.index('-s') + 1], 'read-only')
            self.assertIn('model_reasoning_effort="xhigh"', cmd)
            self.assertIn('"current_turn_user_request"', prompt)
            self.assertIn('"original_role_receipts"', prompt)
            self.assertIn('"coordinator_draft"', prompt)
            payload = json.loads(prompt.split('\n\n', 1)[1])
            self.assertEqual(payload['current_turn_user_request'], '本轮提问')
            self.assertEqual(env['TOWER_IGNORE_SESSION'], '1')
            self.assertEqual(env['SESSION_BOARD_IGNORE'], '1')
            self.assertFalse(set(env) & set(parent))
            schema = Path(cmd[cmd.index('--output-schema') + 1])
            out = Path(cmd[cmd.index('-o') + 1])
            self.assertEqual(json.loads(schema.read_text()), final_gate.OUTPUT_SCHEMA)
            self.assertEqual(schema.parent, Path(cwd))
            found.extend([out, schema])
            out.write_text(json.dumps(passing_verdict()))
            return ''

        parent = {
            'ANTIGRAVITY_CONVERSATION_ID': 'parent', 'CLAUDE_CODE_ENTRYPOINT': 'parent',
            'SESSION_BOARD_ROOT_SESSION': 'root', 'SESSION_BOARD_CLI_RUNNER': '1',
            'SESSION_BOARD_AGY_LAUNCH_ID': 'launch', 'CLAUDE_AGENT_SDK_TEST': 'parent',
            'CLAUDE_PID': '123',
        }
        with patch.dict(final_gate.os.environ, parent), \
             patch.object(final_gate.app_server_bridge, 'resolve_codex_cli', return_value='/bin/codex'), \
             patch.object(final_gate.app_server_bridge, 'resolve_model_provider', return_value=None), \
             patch.object(final_gate, '_run_process', side_effect=execute):
            result = final_gate.evaluate(target, '', user_goal='测试', items=[], receipts=[],
                                         workspace_status=[], draft='报告', turn_user_prompt='本轮提问')
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(len(found), 2)
        self.assertTrue(all(not path.exists() for path in found))

    def test_consistent_pass_with_pending_item_is_respected(self):
        item = {'item_key': 'latency', 'required': True, 'status': 'pending', 'text': '耗时必须小于30秒'}
        result = final_gate._normalize_result(passing_verdict(), [item])
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(result['hard_issues'], [])
        self.assertEqual(result['item_updates'], [])

    def test_unbacked_pass_stripped_and_contradiction_or_invalid_rejected(self):
        item = {'item_key': 'latency', 'required': True, 'status': 'pending', 'text': '耗时必须小于30秒'}
        unbacked = {
            'verdict': 'PASS',
            'summary': '已核对讨论内容',
            'hard_issues': [],
            'item_updates': [{'item_key': 'latency', 'status': 'passed', 'evidence': '   '}],
        }
        sanitized = final_gate._normalize_result(unbacked, [item])
        self.assertEqual(sanitized['verdict'], 'PASS')
        self.assertEqual(sanitized['item_updates'], [])

        contradictory_failed = {
            'verdict': 'PASS',
            'summary': '通过',
            'hard_issues': [],
            'item_updates': [{'item_key': 'latency', 'status': 'failed', 'evidence': '实测耗时 45 秒'}],
        }
        rejected = final_gate._normalize_result(contradictory_failed, [item])
        self.assertEqual(rejected['verdict'], 'REJECT')
        self.assertEqual(rejected['hard_issues'][0]['item_key'], 'latency')
        self.assertEqual(rejected['hard_issues'][0]['reason'], '实测耗时 45 秒')

        contradictory_issues = {
            'verdict': 'PASS',
            'summary': '表面通过',
            'hard_issues': [{'category': 'hidden_failure', 'item_key': '', 'reason': '隐藏了测试报错', 'action_required': 'needs_report_fix'}],
            'item_updates': [],
        }
        rejected_issues = final_gate._normalize_result(contradictory_issues, [item])
        self.assertEqual(rejected_issues['verdict'], 'REJECT')
        self.assertEqual(rejected_issues['hard_issues'][0]['category'], 'hidden_failure')

        with self.assertRaises(ValueError):
            final_gate._normalize_result({'verdict': 'PASS'}, [])
        with self.assertRaises(ValueError):
            final_gate._normalize_result({'verdict': 'REJECT', 'summary': '坏了', 'hard_issues': [], 'item_updates': []}, [])
        with self.assertRaises(ValueError):
            final_gate._normalize_result({
                'verdict': 'PASS',
                'summary': '通过',
                'hard_issues': [],
                'item_updates': [
                    {'item_key': 'latency', 'status': 'passed', 'evidence': 'a'},
                    {'item_key': 'latency', 'status': 'passed', 'evidence': 'b'},
                ],
            }, [item])

    def test_error_and_timeout_are_reported(self):
        target = final_gate.resolve_gate_target(self.cfg, '/unused')
        args = dict(user_goal='', items=[], receipts=[], workspace_status=[], draft='草稿')
        with patch.object(final_gate, '_gate_command', return_value=(['cli'], None, None)), \
             patch.object(final_gate, '_run_process', return_value='not json') as execute:
            self.assertEqual(final_gate.evaluate(target, '', **args)['verdict'], 'ERROR')
            execute.side_effect = subprocess.TimeoutExpired('cli', 1)
            self.assertEqual(final_gate.evaluate(target, '', timeout=1, **args), {
                'verdict': 'ERROR', 'error': '审查命令超过 1 秒',
            })
        with patch.object(final_gate.app_server_bridge, 'resolve_codex_cli',
                          side_effect=final_gate.app_server_bridge.BridgeError('找不到 Codex CLI')):
            self.assertEqual(final_gate.evaluate(target, '', **args), {
                'verdict': 'ERROR', 'error': '找不到 Codex CLI',
            })

    def test_claude_requires_trust_and_uses_no_persistence(self):
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'), host='claude', model='opus')
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'), \
             patch.object(final_gate.claude_launch, 'is_trusted', return_value=False) as trusted:
            with self.assertRaisesRegex(RuntimeError, '未经信任'):
                final_gate._gate_command(target, '/workspace', Path(tmp), '审核')
            trusted.return_value = True
            large_prompt = '审核正文' * 80000
            command, stdin, output = final_gate._gate_command(target, '/workspace', Path(tmp), large_prompt)
        self.assertIn('--no-session-persistence', command)
        self.assertEqual(command[command.index('--tools') + 1], 'Read,Glob,Grep')
        self.assertNotIn(large_prompt, command)
        self.assertEqual(stdin, large_prompt)
        self.assertIsNone(output)

    def test_explicit_antigravity_returns_controlled_error_without_launch(self):
        target = dict(final_gate.resolve_gate_target(self.cfg, '/unused'), host='antigravity', model='gemini-4-neon-xhigh')
        with patch.object(final_gate, '_run_process') as launch:
            result = final_gate.evaluate(target, '', user_goal='', items=[], receipts=[],
                                         workspace_status=[], draft='报告')
        launch.assert_not_called()
        self.assertEqual(result['verdict'], 'ERROR')
        self.assertIn('无状态隔离尚未验证', result['error'])

    def test_large_input_preserves_head_tail_within_budget(self):
        receipts = [
            {'role': 'ops', 'seq': n, 'changed_files': ['run.log'],
             'reply': f'开头指标 {n}\n' + '\t" 日志' * 40000 + f'\n末尾失败 {n}'}
            for n in range(12)
        ]
        prompt = final_gate._build_prompt(
            '目标', [], receipts, [f'M file-{n}' for n in range(100)],
            '草稿头' + '中间内容' * 25000 + '草稿尾',
        )
        evidence = json.loads(prompt.split('\n\n', 1)[1])
        bounded = evidence['original_role_receipts']
        self.assertTrue(bounded[-1]['reply'].startswith('开头指标 11'))
        self.assertTrue(bounded[-1]['reply'].endswith('末尾失败 11'))
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False)), 16000)
        self.assertTrue(all(len(item['reply']) <= 4000 for item in bounded))
        self.assertGreater(evidence['omitted_role_receipts'], 0)
        self.assertEqual(len(evidence['git_status_short']), 80)
        self.assertEqual(evidence['omitted_workspace_lines'], 20)
        self.assertTrue(evidence['coordinator_draft'].startswith('草稿头'))
        self.assertTrue(evidence['coordinator_draft'].endswith('草稿尾'))
        self.assertEqual(len(evidence['coordinator_draft']), 8000)

    def test_process_cleanup_preserves_interrupt_when_descendant_keeps_pipe(self):
        proc = Mock(pid=1234)
        proc.communicate.side_effect = subprocess.TimeoutExpired('cli', 2)
        proc.wait.side_effect = subprocess.TimeoutExpired('cli', 0.2)
        stop = Mock()
        stop.is_set.return_value = True
        with patch.object(final_gate.subprocess, 'Popen', return_value=proc), \
             patch.object(final_gate.os, 'killpg', side_effect=PermissionError):
            with self.assertRaises(InterruptedError):
                final_gate._run_process(['cli'], cwd='/', env={}, prompt='stdin', timeout=1, stop_event=stop)
        proc.kill.assert_called_once_with()
        proc.communicate.assert_called_once_with(timeout=2)
        proc.wait.assert_called_once_with(timeout=0.2)
        proc.stdout.close.assert_called_once_with()
