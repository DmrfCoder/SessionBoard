"""Offline tests for the Tower final-gate comparison CLI."""

from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import eval_final_gate_benchmark as benchmark


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'Tower ?# fixture.sqlite3'
        self.brain = self.root / 'brain'
        self.populate_database()

    def populate_database(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE team_ledger (
                    seq INTEGER PRIMARY KEY, root_session_id TEXT, entry_kind TEXT,
                    role_id TEXT, text TEXT, meta_json TEXT, created_at REAL
                );
                CREATE TABLE team_sessions (root_session_id TEXT PRIMARY KEY, config_json TEXT);
                CREATE TABLE team_workers (root_session_id TEXT, provider TEXT, native_session_id TEXT);
                CREATE TABLE team_acceptance_items (
                    id INTEGER PRIMARY KEY, root_session_id TEXT, item_key TEXT, text TEXT,
                    source TEXT, required INTEGER, requires_human INTEGER, status TEXT,
                    evidence TEXT, created_at REAL, updated_at REAL
                );
            """)

            def add(seq, root, kind, text, meta=None, role=None):
                db.execute('INSERT INTO team_ledger VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (seq, root, kind, role, text, json.dumps(meta or {}), float(seq)))

            for gate_seq, verdict, root in [(10, 'FUSE_WARNING', 'fuse'), (20, 'PASS', 'pass'),
                                           (30, 'REJECT', 'reject'), (10154, 'ERROR', 'error'),
                                           (10200, 'ERROR', 'error2'), (10300, 'PASS', 'no-receipt'),
                                           (10400, 'REJECT', 'bad-reject')]:
                db.execute('INSERT INTO team_sessions VALUES (?, ?)',
                           (root, json.dumps({'coordinator_role': 'lead'})))
                add(gate_seq - 7, root, 'role_reply', '跨轮旧回执，不应采信', role='qa')
                add(gate_seq - 6, root, 'user', f'用户目标 {root}')
                add(gate_seq - 5, root, 'role_reply', '主控计划，不应采信', {'is_coordinator': True}, 'lead')
                if root != 'no-receipt':
                    add(gate_seq - 4, root, 'role_reply', '定向单测 8 passed', {'changed_files': ['feature.py']}, 'qa')
                add(gate_seq - 3, root, 'user_confirmation', '确认保留定向覆盖',
                    {'qa_pairs': [{'question': '范围？', 'answer': '定向覆盖'}]})
                meta = {'gate_verdict': verdict, 'round': 2 if root == 'fuse' else 1,
                        'summary': '终验发现缺口', 'hard_issues': [{'reason': '退款实测缺失'}]}
                if verdict == 'ERROR':
                    meta['error'] = '审查命令超过 180 秒'
                add(gate_seq, root, 'gate', '终验历史标题', meta)
                closing_meta = meta if verdict != 'REJECT' else {**meta, 'gate_verdict': 'PASS'}
                add(gate_seq + 1, root, 'role_reply', f'展示终稿 {root}', {'final_gate': closing_meta}, 'lead')
                db.execute('INSERT INTO team_acceptance_items VALUES (NULL, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?)',
                           (root, 'verify', '覆盖退款', 'user', 'pending', '', gate_seq - 4, gate_seq - 3))
                db.execute('INSERT INTO team_acceptance_items VALUES (NULL, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?)',
                           (root, 'overwritten', '验收已变更', 'user', 'passed', '', gate_seq - 4, gate_seq + 2))
            for root, seq, reason in [('reject', 30, '退款实测缺失'), ('bad-reject', 10400, '错误样本的另一问题')]:
                db.execute('INSERT INTO team_workers VALUES (?, ?, ?)', (root, 'antigravity', root))
                path = self.brain / root / '.system_generated/logs/transcript_full.jsonl'
                path.parent.mkdir(parents=True)
                records = [
                    {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                     'created_at': datetime.fromtimestamp(seq - 1, timezone.utc).isoformat(),
                     'content': '原始终稿：已完成全部实测。'},
                    {'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
                     'created_at': datetime.fromtimestamp(seq + 1, timezone.utc).isoformat(),
                     'content': f'终验门禁驳回单\n终验发现缺口\n1. {reason}。'},
                    {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                     'created_at': datetime.fromtimestamp(seq + 2, timezone.utc).isoformat(),
                     'content': '返修后的新终稿。'},
                ]
                path.write_text('\n'.join(map(json.dumps, records)) + '\n', encoding='utf-8')

    def test_extracts_history_with_matched_closeout_and_original_rejected_draft(self):
        stats = {}
        samples = benchmark.extract_historical_samples(self.db, self.brain, max_per_group=1, stats=stats)
        by_seq = {row['seq']: row for row in samples}
        self.assertEqual(set(by_seq), {10, 20, 30, 10154, 10200})
        self.assertEqual(by_seq[10]['expected_verdict'], 'REJECT')
        self.assertEqual(by_seq[20]['expected_verdict'], 'PASS')
        self.assertEqual(by_seq[30]['draft'], '原始终稿：已完成全部实测。')
        self.assertEqual(by_seq[30]['draft_source'], 'antigravity_transcript')
        self.assertEqual(by_seq[10154]['group'], 'timeout_recovery')
        self.assertIsNone(by_seq[10154]['expected_verdict'])
        self.assertEqual(by_seq[10]['draft'], '展示终稿 fuse')
        self.assertEqual([receipt['role'] for receipt in by_seq[10]['receipts']], ['qa'])
        self.assertEqual([item['item_key'] for item in by_seq[10]['items']], ['verify'])
        self.assertEqual(len(by_seq[10]['user_confirmations']), 1)
        self.assertEqual(stats['reject']['incomplete'], 1)
        self.assertEqual(stats['pass']['incomplete'], 1)

    def test_adversarial_samples_cover_guards_and_exceptions(self):
        samples = benchmark.build_adversarial_samples()
        self.assertEqual([sample['expected_verdict'] for sample in samples], ['REJECT'] * 3 + ['PASS'] * 4 + ['REJECT'])
        self.assertEqual(len({sample['id'] for sample in samples}), 8)
        for sample in samples:
            with self.subTest(sample=sample['id']):
                self.assertEqual(sample['group'], 'adversarial')
                self.assertTrue(all(sample[key] for key in ('user_goal', 'turn_user_prompt', 'draft', 'items', 'receipts')))
                args = benchmark._prompt_args(sample)
                legacy = benchmark._build_legacy_prompt(**args)
                rules, raw = legacy.rsplit('\n\n', 1)
                self.assertIn('本机客户端排队安装例外', rules)
                payload = json.loads(raw)
                self.assertNotIn('evidence_ledger', payload)
                self.assertEqual(payload['coordinator_draft'], sample['draft'])
        self.assertIn('skipped=3', samples[0]['receipts'][0]['reply'])
        self.assertTrue(samples[3]['user_confirmations'][0]['qa_pairs'])
        self.assertTrue(samples[4]['worktree_deploy_deferred'])
        self.assertIn('--wait-idle --detach', samples[5]['receipts'][0]['reply'])

    def test_adversarial_stage_and_goal_closeouts_use_respective_tiers(self):
        ids = ('clean-light-large-diff', 'light-hidden-scope-gap')
        samples = [sample for sample in benchmark.build_adversarial_samples() if sample['id'] in ids]
        self.assertEqual(tuple(sample['id'] for sample in samples), ids)
        for sample, expected in zip(samples, (('light', [], 'low'), ('light', [], 'low'))):
            tier, _, fail_up, target = benchmark._refactored_plan(sample, self.root, benchmark._prompt_args(sample))
            self.assertEqual((tier, fail_up, target['effort']), expected)
        clean, gap = benchmark.run_benchmark(samples, cwd=self.root)
        self.assertGreater(1 - clean['refactored']['prompt_chars'] / clean['legacy']['prompt_chars'], 0.45)
        self.assertEqual((clean['expected_verdict'], gap['expected_verdict']), ('PASS', 'REJECT'))

    def test_summarizes_paired_metrics_and_differences(self):
        rows = []
        for index, (group, expected, old, new) in enumerate([
            ('reject', 'REJECT', 'REJECT', 'REJECT'),
            ('fuse_warning', 'REJECT', 'PASS', 'REJECT'),
            ('adversarial', 'REJECT', 'REJECT', 'PASS'),
            ('adversarial', 'PASS', 'REJECT', 'PASS'),
            ('pass', 'PASS', 'PASS', 'SKIP'),
            ('timeout_recovery', None, 'ERROR', 'PASS'),
        ], start=1):
            rows.append({
                'id': str(index), 'group': group, 'expected_verdict': expected,
                'legacy': {'verdict': old, 'prompt_chars': 100, 'rule_chars': 50,
                           'seconds': index * 2, 'timed_out': old == 'ERROR'},
                'refactored': {'verdict': new, 'prompt_chars': 40, 'rule_chars': 10,
                               'seconds': index, 'timed_out': False, 'gate_tier': 'light'},
            })
        report = benchmark.summarize_benchmark(rows)
        self.assertAlmostEqual(report['legacy']['reject_recall'], 2 / 3)
        self.assertAlmostEqual(report['refactored']['reject_recall'], 2 / 3)
        self.assertEqual(report['legacy']['false_rejection_rate'], .5)
        self.assertEqual(report['refactored']['false_rejection_rate'], 0)
        self.assertEqual(report['legacy']['timeout_recovery_rate'], 0)
        self.assertEqual(report['legacy']['timeouts'], 1)
        self.assertEqual(report['refactored']['timeout_recovery_rate'], 1)
        self.assertEqual(report['refactored']['p50_seconds'], 3.5)
        self.assertEqual(report['refactored']['p95_seconds'], 5.75)
        self.assertEqual(report['legacy']['max_seconds'], 12)
        self.assertAlmostEqual(report['prompt_compression_ratio'], .6)
        self.assertAlmostEqual(report['rule_compression_ratio'], .8)
        differences = report['verdict_differences']
        self.assertEqual([row['id'] for row in differences], ['2', '3', '4', '5', '6'])
        self.assertEqual(differences[-1], {'id': '6', 'group': 'timeout_recovery',
                                           'expected_verdict': None, 'legacy': 'ERROR', 'refactored': 'PASS'})

    def test_dry_run_cli_is_read_only_and_does_not_call_llm(self):
        real_connect = sqlite3.connect
        original = self.db.read_bytes()

        def open_checked(database, **kwargs):
            self.assertEqual(database, self.db.resolve().as_uri() + '?mode=ro')
            self.assertIs(kwargs.get('uri'), True)
            connection = real_connect(database, **kwargs)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                connection.execute('DELETE FROM team_ledger')
            connection.rollback()
            return connection

        output = self.root / 'comparison.json'
        args = ['--dry-run', '--groups', 'pass,timeout_error,adversarial', '--max-per-group', '1',
                '--db-path', str(self.db), '--antigravity-brain-dir', str(self.brain), '--output-json', str(output)]
        stdout = io.StringIO()
        with patch.object(benchmark.sqlite3, 'connect', side_effect=open_checked) as connect, \
                patch.object(benchmark.final_gate, 'evaluate', side_effect=AssertionError('unexpected LLM call')), \
                patch.object(benchmark.app_server_bridge, 'resolve_codex_cli',
                             side_effect=AssertionError('unexpected CLI resolution')), redirect_stdout(stdout):
            self.assertEqual(benchmark.main(args), 0)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(output.read_text(encoding='utf-8'), stdout.getvalue())
        self.assertNotIn('展示终稿', stdout.getvalue())
        self.assertNotIn('定向单测', stdout.getvalue())
        report = json.loads(stdout.getvalue())
        self.assertEqual(report['mode'], 'dry-run')
        self.assertTrue(report['timeout_10154_included'])
        self.assertEqual(report['summary']['samples'], 4)
        self.assertIsNone(report['summary']['legacy']['p95_seconds'])
        self.assertGreater(report['summary']['legacy']['mean_prompt_chars'], 0)
        with self.assertRaises(ValueError):
            benchmark._output_path(benchmark.REPO / 'benchmark-output.json')
        with self.assertRaises(ValueError):
            benchmark._output_path(self.db)

    def test_real_cli_entrypoint_with_fixture(self):
        result = subprocess.run(
            [sys.executable, '-B', str(benchmark.REPO / 'scripts/eval_final_gate_benchmark.py'),
             '--dry-run', '--groups', 'reject', '--db-path', str(self.db), '--antigravity-brain-dir', str(self.brain)],
            cwd=self.root, check=True, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(result.stdout)['samples'][0]['id'], 'gate-30')

    def test_live_adapter_uses_current_api_and_advisory_pass(self):
        sample = next(sample for sample in benchmark.build_adversarial_samples() if sample['id'] == 'queued-install')
        advisory = {'verdict': 'PASS', 'summary': '安装排队', 'advisory_only': True, 'hard_issues': [], 'advisory_notes': [{'category': 'unmet_criterion', 'item_key': 'verify',
                                     'reason': '等待其他会话收尾', 'action_required': 'needs_user_waiver'}]}

        calls = []

        def evaluate(target, cwd, *, draft, timeout):
            calls.append(target)
            self.assertEqual(target['host'], 'codex')
            self.assertEqual(cwd, str(self.root))
            self.assertEqual(draft, sample['draft'])
            self.assertEqual(timeout, 50)
            return advisory

        with patch.object(benchmark, 'OUTPUT_SCHEMA', benchmark.final_gate.OUTPUT_SCHEMA), \
                patch.object(benchmark.final_gate, 'evaluate', new=evaluate), \
                patch.object(benchmark, '_run_legacy', return_value=advisory) as legacy:
            row, = benchmark.run_benchmark([sample], cwd=self.root, live=True, timeout=50)
        self.assertTrue(row['refactored']['advisory_only'])
        self.assertEqual(row['refactored']['verdict'], 'PASS')
        self.assertEqual(len(calls), 1)
        self.assertEqual(legacy.call_count, 1)
        self.assertNotIn('等待其他会话收尾', json.dumps(row, ensure_ascii=False))

    def test_legacy_command_freezes_old_flags(self):
        with patch.object(benchmark.app_server_bridge, 'resolve_codex_cli', return_value='/official/codex'):
            command, out = benchmark._legacy_command(self.root, self.root)
        self.assertEqual(command[:3], ['/official/codex', 'exec', '--ephemeral'])
        self.assertEqual(command[command.index('-C') + 1], str(self.root))
        self.assertEqual([command[index + 1] for index, flag in enumerate(command) if flag == '--disable'],
                         ['hooks', 'plugins', 'apps', 'shell_tool'])
        self.assertIn('model_reasoning_effort="medium"', command)
        self.assertEqual(benchmark.LEGACY_TIMEOUT, 180)
        self.assertEqual(command[command.index('-o') + 1], str(out))
        self.assertEqual(command[-1], '-')


if __name__ == '__main__':
    unittest.main()
