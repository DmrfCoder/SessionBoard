from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai.core import quota_usage as quota

NOW = 1_790_000_000
ROOT = '10000000-0000-4000-8000-000000000000'
CHILD = '20000000-0000-4000-8000-000000000000'
WORKER = '30000000-0000-4000-8000-000000000000'
OTHER = '40000000-0000-4000-8000-000000000000'


def timestamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def codex_event(at, kind, **payload):
    return dict(timestamp=timestamp(at), type=kind, payload=payload)


def token_event(at, counts, last=None):
    def usage(values):
        inp, cache, write, out = values
        return dict(input_tokens=inp, cached_input_tokens=cache, cache_write_input_tokens=write,
                    output_tokens=out, total_tokens=inp + out, reasoning_output_tokens=out)
    return codex_event(at, 'event_msg', type='token_count',
                       info={'total_token_usage': usage(counts), 'last_token_usage': usage(last or counts)})


def claude_event(at, identity=None, model='claude-opus', **fields):
    return dict(type='assistant', timestamp=timestamp(at), **fields,
                message=dict(id=identity, model=model, usage={
                    'input_tokens': 10, 'cache_read_input_tokens': 20,
                    'cache_creation_input_tokens': 30, 'output_tokens': 40,
                }))


def agy_event(at, step, model=None, inp=12):
    return dict(type='PLANNER_RESPONSE', source='MODEL', created_at=timestamp(at), step_index=step,
                model=model, input_tokens=inp, cache_read_tokens=100, output_tokens=4)


class QuotaUsageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.usage = quota.QuotaUsage(home=self.home)
        for patcher in (patch.object(session_hosts, 'DATA_DIR', self.home),
                        patch.object(session_hosts, 'DB', self.home / 'session-hosts.sqlite3'),
                        patch.object(quota.paths, 'DATA_DIR', self.home)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def codex_file(self, sid=ROOT):
        return self.home / '.codex' / 'sessions' / f'rollout-{sid}.jsonl'

    def agy_file(self, sid=ROOT, name='transcript.jsonl'):
        return self.home / '.gemini' / 'antigravity' / 'brain' / sid / '.system_generated' / 'logs' / name

    def write(self, path, *rows, mode='ab'):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode) as stream:
            for row in rows:
                stream.write((json.dumps(row) + '\n').encode())
        os.utime(path, (NOW, NOW))

    def report(self, host='codex', window='7d', model='all', **kwargs):
        return self.usage.report(host, window, model, now=kwargs.pop('now', NOW), **kwargs)

    def test_codex_delta_ignores_repeated_counter_and_fork_baseline(self):
        self.write(
            self.codex_file(),
            codex_event(NOW - 20, 'turn_context', model='gpt-one'),
            token_event(NOW - 19, (1000, 500, 25, 100), (50, 20, 4, 10)),
            token_event(NOW - 18, (1000, 500, 25, 100), (50, 20, 4, 10)),
            codex_event(NOW - 18, 'turn_context', model='gpt-two'),
            token_event(NOW - 17, (1100, 580, 25, 130), (100, 80, 0, 30)),
        )
        data = self.report()
        self.assertEqual(data['totals'], {
            'uncachedInputTokens': 50, 'cacheReadTokens': 100, 'cacheWriteTokens': 4,
            'outputTokens': 40, 'tokens': 194, 'weighted': 265, 'eventCount': 2, 'sessionCount': 1,
        })
        self.assertEqual(data['sessions'][0]['models'], ['gpt-one', 'gpt-two'])
        self.assertEqual(self.report(model='gpt-one')['totals']['tokens'], 64)
        self.assertEqual(self.report(model='gpt-two')['totals']['weighted'], 178)

    def test_codex_archive_zstd_and_optional_decompressor(self):
        binary = shutil.which('zstd')
        if not binary:
            self.skipTest('zstd CLI unavailable')
        path = self.home / '.codex' / 'archived_sessions' / f'rollout-{ROOT}.jsonl.zst'
        path.parent.mkdir(parents=True)
        raw = (json.dumps(token_event(NOW - 10, (10, 0, 0, 2))) + '\n').encode()
        with path.open('wb') as stream:
            subprocess.run([binary, '-c'], input=raw, stdout=stream, check=True)
        os.utime(path, (NOW, NOW))
        self.assertEqual(self.report()['totals']['tokens'], 12)
        with patch.object(quota.shutil, 'which', return_value=None), patch.dict('sys.modules', {'zstandard': None}):
            self.usage = quota.QuotaUsage(home=self.home)
            self.assertEqual(self.report()['totals']['tokens'], 0)

    def test_claude_final_message_request_fallback_and_sidechain_dedup(self):
        project = self.home / '.claude' / 'projects' / 'demo'
        early = claude_event(NOW - 40, 'one')
        early['message']['usage']['output_tokens'] = 1
        final = claude_event(NOW - 39, 'one')
        mirror = claude_event(NOW - 38, 'one', isSidechain=True)
        error = claude_event(NOW - 33, 'error', isApiErrorMessage=True)
        error['message']['usage'] = {}
        self.write(project / (ROOT + '.jsonl'), early, final, mirror,
                   claude_event(NOW - 36, None, requestId='two'),
                   claude_event(NOW - 35, None, requestId='two'),
                   claude_event(NOW - 34, 'synthetic', model='<synthetic>'),
                   error,
                   claude_event(NOW - 33, 'inline', isSidechain=True))
        self.write(project / ROOT / 'subagents' / 'agent-demo.jsonl', mirror,
                   claude_event(NOW - 33, 'inline', isSidechain=True),
                   claude_event(NOW - 30, 'agent', isSidechain=True))
        data = self.report('claude')
        self.assertEqual(data['totals']['eventCount'], 4)
        self.assertEqual(data['totals']['tokens'], 400)
        self.assertEqual([data['totals'][key] for key in quota.FIELDS], [40, 80, 120, 160])
        self.assertEqual(data['sessions'][0]['sessionId'], session_hosts.canonical('claude', ROOT))

    def test_antigravity_prefers_short_transcript_and_keeps_unlabelled_usage(self):
        self.write(self.agy_file(ROOT, 'transcript_full.jsonl'), agy_event(NOW - 5, 1, 'wrong', 999))
        self.write(self.agy_file(ROOT), agy_event(NOW - 40, 1, 'gemini', 1),
                   agy_event(NOW - 40, 1, 'gemini', 14), agy_event(NOW - 39, 2))
        self.write(self.agy_file(OTHER, 'transcript_full.jsonl'), agy_event(NOW - 35, 1))
        data = self.report('antigravity')
        self.assertEqual(data['totals']['tokens'], 350)
        self.assertEqual(data['totals']['eventCount'], 3)
        self.assertEqual([row['id'] for row in data['models']], ['gemini', 'unknown'])
        self.assertEqual(data['models'][1]['label'], '未标注模型')
        unknown = self.report('antigravity', model='unknown')
        self.assertEqual(unknown['totals']['tokens'], 116)
        self.assertEqual(unknown['sessions'][0]['tokenShare'], 1)
        with_metadata = self.report('antigravity', refresh=True, session_info={
            session_hosts.canonical('antigravity', OTHER): {'model': 'from-board'},
        })
        self.assertEqual([row['id'] for row in with_metadata['models']], ['gemini', 'from-board'])

    def test_cli_and_team_merge_keeps_event_host_and_ignores_copied_fork_history(self):
        root = session_hosts.canonical('antigravity', ROOT)
        quota.cli_continuations.bind_child(WORKER, 'codex', CHILD)
        self.write(self.codex_file(WORKER), token_event(NOW - 100, (10, 0, 0, 0)))
        self.write(self.codex_file(CHILD), token_event(NOW - 100, (10, 0, 0, 0)),
                   token_event(NOW - 10, (30, 0, 0, 0), (20, 0, 0, 0)))
        self.write(self.agy_file(ROOT), agy_event(NOW - 12, 1, 'gemini'))
        with patch.object(quota.teams, 'root_for_worker_session', side_effect={WORKER: root}.get):
            # The binding is created with the current clock. Set its visible
            # fork boundary here so the fixture can use a fixed clock.
            with patch.object(quota.cli_continuations, 'get', return_value={
                'cli_chain': [{'cli_id': CHILD, 'created_at': NOW - 20, 'mode': 'fork'}],
            }):
                data = self.report(session_info={root: {'title': 'Main', 'provider': 'antigravity', 'navigable': True}})
        self.assertEqual(data['totals']['tokens'], 30)
        self.assertEqual(len(data['sessions']), 1)
        row = data['sessions'][0]
        self.assertEqual((row['sessionId'], row['host'], row['rootHost'], row['mergedCount']),
                         (root, 'codex', 'antigravity', 3))
        self.assertEqual(row['title'], 'Main')
        self.assertTrue(row['navigable'])
        self.assertEqual(next(host['tokens'] for host in data['hosts'] if host['id'] == 'antigravity'), 116)

    def test_rolling_windows_filter_events_and_keep_full_denominator(self):
        self.write(self.codex_file(),
                   token_event(NOW - quota.WINDOWS['7d'] - 0.5, (19, 0, 0, 0)),
                   token_event(NOW - quota.WINDOWS['7d'], (29, 0, 0, 0)),
                   token_event(NOW - quota.WINDOWS['24h'] - 1, (34, 0, 0, 0)),
                   token_event(NOW - quota.WINDOWS['24h'], (37, 0, 0, 0)),
                   token_event(NOW - quota.WINDOWS['5h'] - 1, (39, 0, 0, 0)),
                   token_event(NOW - quota.WINDOWS['5h'], (45, 0, 0, 0)),
                   token_event(NOW + 10, (100, 0, 0, 0)))
        self.write(self.codex_file(OTHER), token_event(NOW - 1, (10, 0, 0, 0)))
        for window, tokens, hours in [('7d', 36, 168), ('24h', 21, 24), ('5h', 16, 5)]:
            data = self.report(window=window)
            self.assertEqual(data['totals']['tokens'], tokens)
            self.assertEqual(data['windowHours'], hours)
            self.assertAlmostEqual(sum(row['tokenShare'] for row in data['sessions']), 1)
            self.assertAlmostEqual(sum(row['weightedShare'] for row in data['sessions']), 1)
        self.assertEqual(self.report(window='5h', now=NOW + 0.1)['totals']['tokens'], 10)
        self.assertEqual(self.report(window='5h', now=NOW + 10)['totals']['tokens'], 65)

    def test_projects_normalize_worktrees_and_keep_unknown_in_filtered_totals(self):
        main = self.home / 'main'
        subdir = main / 'nested'
        subdir.mkdir(parents=True)
        (main / '.git').mkdir()
        worktree = self.home / 'linked'
        worktree.mkdir()
        (worktree / '.git').write_text(f'gitdir: {main}/.git/worktrees/demo')
        self.write(self.codex_file(ROOT), codex_event(NOW - 10, 'session_meta', id=ROOT, cwd=str(subdir)),
                   codex_event(NOW - 9, 'turn_context', model='one'),
                   token_event(NOW - 8, (30, 0, 0, 1)))
        self.write(self.codex_file(CHILD), codex_event(NOW - 9, 'turn_context', cwd=str(worktree), model='two'),
                   token_event(NOW - 8, (10, 0, 0, 0)))
        self.write(self.codex_file(OTHER), codex_event(NOW - 9, 'turn_context', model='one'),
                   token_event(NOW - 8, (22, 0, 0, 0)))

        def check(report):
            projects, totals = report['projects'], report['totals']
            for field in ('tokens', 'weighted', 'sessionCount'):
                self.assertAlmostEqual(sum(row[field] for row in projects), totals[field])
            for field in ('tokenShare', 'weightedShare'):
                self.assertAlmostEqual(sum(row[field] for row in projects), 1)

        roots = {str(main): 'Known folder'}
        report = self.report(codex_roots=roots)
        self.assertEqual([(row['id'], row['name'], row['sessionCount']) for row in report['projects']],
                         [(str(main), 'Known folder', 2), ('unknown', '未归属项目', 1)])
        check(report)
        check(self.report(model='one', codex_roots=roots))
        check(self.report(window='5h', model='two', codex_roots=roots))

        folder = self.home / 'claude'
        event = claude_event(NOW - 5, 'cwd-test')
        self.write(self.home / '.claude' / 'projects' / 'demo' / (ROOT + '.jsonl'),
                   {'type': 'user', 'cwd': str(folder)}, event)
        check(self.report('claude', refresh=True))
        self.assertEqual(self.report('claude')['sessions'][0]['projectPath'], str(folder))

    def test_antigravity_history_reads_workspace_or_parent_from_summary_db(self):
        folder = self.home / 'project with spaces'
        dbfile = self.home / '.gemini' / 'antigravity' / 'conversation_summaries.db'
        dbfile.parent.mkdir(parents=True)
        with sqlite3.connect(dbfile) as db:
            db.execute('CREATE TABLE conversation_summaries (conversation_id, workspace_uris, parent_conversation_id)')
            db.executemany('INSERT INTO conversation_summaries VALUES (?, ?, ?)',
                           [(ROOT, json.dumps([folder.as_uri()]), None), (CHILD, '[]', ROOT)])
        self.write(self.agy_file(CHILD), agy_event(NOW - 1, 1, 'gemini'))
        event = agy_event(NOW - 1, 1, 'gemini')
        event['workspace'] = str(folder)
        self.write(self.agy_file(OTHER), event)
        report = self.report('antigravity')
        project, = report['projects']
        self.assertEqual((project['id'], project['sessionCount'], project['tokenShare']), (str(folder), 2, 1))
        self.assertEqual(project['eventCount'], report['totals']['eventCount'])

    def test_blank_historical_title_uses_readable_fallback(self):
        self.write(self.agy_file(), agy_event(NOW - 12, 1, 'gemini'))
        sid = session_hosts.canonical('antigravity', ROOT)
        row, = self.report('antigravity', session_info={sid: {'title': ' \n\t', 'navigable': False}})['sessions']
        self.assertEqual(row['title'], f'Antigravity 会话 {sid[:8]}')
        self.assertFalse(row['navigable'])

    def test_append_after_partial_line_matches_full_scan_and_handles_replacement(self):
        file = self.codex_file()
        self.write(file, token_event(NOW - 3, (10, 0, 0, 0)))
        raw = (json.dumps(token_event(NOW - 2, (20, 0, 0, 0))) + '\n').encode()
        with file.open('ab') as stream:
            stream.write(raw[:60])
        self.assertEqual(self.report()['totals']['tokens'], 10)
        with file.open('ab') as stream:
            stream.write(raw[60:])
        self.assertEqual(self.report()['totals']['tokens'], 10)
        with patch.object(quota, '_read_events', wraps=quota._read_events) as parse:
            current = self.report(refresh=True)
            self.assertEqual(current['totals']['tokens'], 20)
            self.assertEqual(len(parse.call_args.args[3].events), 2)
            self.assertEqual(parse.call_args.args[3].offset, file.stat().st_size)
        cold = quota.QuotaUsage(home=self.home).report(now=NOW)
        self.assertEqual(current, cold)
        self.write(file, token_event(NOW - 1, (6, 0, 0, 0)), mode='wb')
        self.assertEqual(self.report(refresh=True)['totals']['tokens'], 6)
        file.unlink()
        self.assertEqual(self.report(refresh=True)['totals']['tokens'], 0)
