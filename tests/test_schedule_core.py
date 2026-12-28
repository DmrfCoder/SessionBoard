"""Isolated tests for calendar calculations and the schedule ledger."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from tatai import paths
from tatai.core import schedule_cron as cron
from tatai.core import schedule_store as store


def stamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()


class ScheduleCronTests(unittest.TestCase):
    def test_timezone_validation_and_default_round_trip(self):
        zone, name = cron.resolve_timezone('Asia/Shanghai')
        self.assertEqual(zone.key, name)
        self.assertEqual(cron.resolve_timezone('+05:30')[1], '+05:30')
        self.assertEqual(cron.resolve_timezone('UTC')[1], 'UTC')
        local, name = cron.resolve_timezone()
        now = datetime.now(timezone.utc)
        self.assertEqual(now.astimezone(local).utcoffset(), now.astimezone().utcoffset())
        self.assertEqual(now.astimezone(cron.resolve_timezone(name)[0]).utcoffset(), now.astimezone().utcoffset())
        for invalid in ('Mars/Olympus', '../UTC', '/etc/localtime', '+33:00', 12):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                cron.resolve_timezone(invalid)

    def test_lists_ranges_steps_and_names(self):
        expr = '0,5-25/10,40-50 8,10-12 */2 JAN,FeB MON-FRI'
        before = stamp('2026-01-02T23:58:00')
        self.assertEqual(cron.next_cron_time(expr, before, 'Asia/Shanghai'), stamp('2026-01-05T00:00:00'))
        self.assertEqual(
            cron.next_cron_time(expr, stamp('2026-02-02T23:00:05'), 'Asia/Shanghai'),
            stamp('2026-02-03T00:00:00'),
        )
        self.assertEqual(cron.next_cron_time('*/15 0 * * *', stamp('2026-01-01T00:00:00'), 'UTC'),
                         stamp('2026-01-01T00:15:00'))
        for expr in ('60 * * * *', '* 24 * * *', '* * 0 * *', '* * * JAX *', '* * * * 8',
                     '* * * * 5-2', '* * * *', '* * 3/5 * *', '* * */0 * *', '* *, * * *',
                     '0 0 * * * *', '@daily', None):
            with self.subTest(expr=expr), self.assertRaises(ValueError):
                cron.validate_cron(expr)

    def test_vixie_dom_dow_and_sunday_aliases(self):
        friday = stamp('2026-01-09T00:00:00')
        sunday = stamp('2026-01-11T00:00:00')
        monday = stamp('2026-01-12T00:00:00')
        for alias in ('0', '7', 'SUN', '7-7', 'sun-sun', '0,7', 'SAT-SUN'):
            with self.subTest(alias=alias):
                self.assertEqual(cron.next_cron_time(f'0 0 * * {alias}', friday + 86400, 'UTC'), sunday)
        self.assertEqual(cron.next_cron_time('0 0 13 * Mon', friday, 'UTC'), monday)
        self.assertEqual(cron.next_cron_time('0 0 13 * Mon', monday, 'UTC'), monday + 86400)
        self.assertEqual(cron.next_cron_time('0 0 13 * *', friday, 'UTC'), monday + 86400)
        self.assertEqual(cron.next_cron_time('0 0 */2 * Mon', friday, 'UTC'), stamp('2026-01-19'))
        self.assertEqual(cron.next_cron_time('0 0 * * MON-SUN', friday + 86400, 'UTC'), sunday)

    def test_leap_year_month_lengths_and_year_rollover(self):
        cases = (
            ('0 0 29 FEB *', '2096-02-29', '2104-02-29'),
            ('0 0 31 * *', '2026-01-31', '2026-03-31'),
            ('0 0 1 JAN *', '2026-12-31T23:59:59', '2027-01-01'),
            ('0 0 30 FEB *', '2026-01-01', None),
            ('0 0 1 JAN *', '2025-12-31T18:30:00', '2026-01-01'),
        )
        for expr, after, expected in cases:
            with self.subTest(expr=expr, after=after):
                self.assertEqual(cron.next_cron_time(expr, stamp(after), 'UTC'), stamp(expected) if expected else None)

    def test_dst_gap_and_both_folds_follow_real_time(self):
        zone = 'America/New_York'
        self.assertEqual(cron.next_cron_time('30 2 * * *', stamp('2026-03-08'), zone), stamp('2026-03-09T06:30'))
        before = stamp('2026-11-01T05:45')
        second = stamp('2026-11-01T06:30')
        self.assertEqual(cron.next_cron_time('30 1 * * *', before, zone), second)
        self.assertEqual(cron.next_cron_time('30 1 * * *', second, zone), stamp('2026-11-02T06:30'))
        self.assertEqual(cron.next_cron_time('15,50 1 * * *', before, zone), stamp('2026-11-01T05:50'))

    def test_overnight_quiet_defer_coalesces_and_silent_preserves_time(self):
        quiet = cron.validate_quiet_hours({'start': '23:00', 'end': '08:00', 'action': 'defer'})
        first = stamp('2026-01-01T22:00')
        end = stamp('2026-01-02T08:00')
        self.assertFalse(cron.is_in_quiet_hours(first, quiet, 'UTC'))
        self.assertTrue(cron.is_in_quiet_hours(first + 3600, quiet, 'UTC'))
        self.assertTrue(cron.is_in_quiet_hours(end - 1, quiet, 'UTC'))
        self.assertFalse(cron.is_in_quiet_hours(end, quiet, 'UTC'))
        self.assertEqual(cron.next_quiet_end(end - 1, quiet, 'UTC'), end)
        self.assertIsNone(cron.next_quiet_end(end, quiet, 'UTC'))
        job = {'schedule_kind': 'cron', 'cron_expr': '0 * * * *', 'timezone': 'UTC', 'quiet_hours': quiet}
        self.assertEqual(cron.compute_next_run(job, after_ts=first), end)
        self.assertEqual(cron.preview_next_runs(job, now_ts=first, count=2), [
            {'scheduled_for': end, 'local_iso': '2026-01-02T08:00:00+00:00'},
            {'scheduled_for': end + 3600, 'local_iso': '2026-01-02T09:00:00+00:00'},
        ])
        job['quiet_hours'] = dict(quiet, action='silent')
        self.assertEqual(cron.compute_next_run(job, after_ts=first), first + 3600)
        for cfg in ({}, {'start': '3:00', 'end': '08:00', 'action': 'defer'}, dict(quiet, end='23:00'),
                    dict(quiet, action='skip')):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                cron.validate_quiet_hours(cfg)

    def test_quiet_end_in_dst_gap_and_once_deferred_past_original_time(self):
        quiet = {'start': '23:00', 'end': '02:30', 'action': 'defer'}
        scheduled = stamp('2026-03-08T05:00')
        job = {
            'schedule_kind': 'once', 'run_at': scheduled, 'timezone': 'America/New_York', 'quiet_hours': quiet,
        }
        self.assertEqual(cron.compute_next_run(job, after_ts=scheduled + 60), stamp('2026-03-08T07:00'))
        self.assertEqual(cron.preview_next_runs(job, now_ts=scheduled + 60, count=5), [
            {'scheduled_for': stamp('2026-03-08T07:00'), 'local_iso': '2026-03-08T03:00:00-04:00'},
        ])

    def test_interval_preview_uses_fixed_anchor(self):
        now = stamp('2026-01-01')
        job = {'schedule_kind': 'interval', 'interval_seconds': 90, 'timezone': '+05:30'}
        runs = cron.preview_next_runs(job, now_ts=now, count=3)
        self.assertEqual([run['scheduled_for'] for run in runs], [now + 90, now + 180, now + 270])
        self.assertEqual(runs[0]['local_iso'], '2026-01-01T05:31:30+05:30')
        once = {'schedule_kind': 'once', 'delay_seconds': 30, 'timezone': 'UTC'}
        self.assertEqual(len(cron.preview_next_runs(once, now_ts=now)), 1)

    def test_misfire_strict_boundary_and_policy_selection(self):
        due = stamp('2026-01-01')
        job = {
            'schedule_kind': 'interval', 'interval_seconds': 120, 'created_at': due - 120,
            'next_run_at': due, 'timezone': 'UTC', 'misfire_grace_seconds': 450,
        }
        scheduled = cron.resolve_misfire(dict(job, misfire_policy='skip'), now_ts=due + 60)
        self.assertEqual(scheduled, {
            'action': 'run', 'scheduled_for': due, 'next_run_at': due + 120,
            'trigger_source': 'scheduled', 'missed_count': 0,
        })
        for policy, action, selected in (('skip', 'skip', due), ('run_once', 'run', due),
                                         ('run_latest', 'run', due + 240)):
            with self.subTest(policy=policy):
                decision = cron.resolve_misfire(dict(job, misfire_policy=policy), now_ts=due + 301)
                self.assertEqual(decision, {
                    'action': action, 'scheduled_for': selected, 'next_run_at': due + 360,
                    'trigger_source': 'misfire', 'missed_count': 3,
                })
        latest = dict(job, misfire_grace_seconds=30, misfire_policy='run_latest')
        self.assertEqual(cron.resolve_misfire(latest, now_ts=due + 271)['action'], 'missed')
        self.assertEqual(cron.resolve_misfire(latest, now_ts=due + 270)['action'], 'run')
        for policy in ('skip', 'run_once'):
            self.assertEqual(cron.resolve_misfire(dict(latest, misfire_policy=policy), now_ts=due + 61)['action'], 'missed')

    def test_long_backlog_and_deferred_latest_within_current_quiet_window(self):
        due = stamp('2024-01-01')
        now = stamp('2026-01-01')
        job = {
            'schedule_kind': 'cron', 'cron_expr': '* * * * *', 'next_run_at': due, 'timezone': 'UTC',
            'misfire_grace_seconds': 120, 'misfire_policy': 'run_latest',
        }
        decision = cron.resolve_misfire(job, now_ts=now)
        self.assertEqual(decision['scheduled_for'], now)
        self.assertEqual(decision['next_run_at'], now + 60)
        self.assertEqual(decision['missed_count'], int(now - due) // 60 - 1)
        self.assertEqual(cron.resolve_misfire(dict(job, quiet_hours={
            'start': '23:00', 'end': '08:00', 'action': 'defer',
        }, next_run_at=stamp('2024-01-01T08:00')), now_ts=now)['missed_count'], 731 * 15 * 60)

        due = stamp('2026-01-01T08:00')
        job.update(cron_expr='30 23 * * *', next_run_at=due, quiet_hours={
            'start': '23:00', 'end': '08:00', 'action': 'defer',
        }, misfire_grace_seconds=86400)
        decision = cron.resolve_misfire(job, now_ts=stamp('2026-01-03T23:45'))
        self.assertEqual(decision['scheduled_for'], stamp('2026-01-03T08:00'))
        self.assertEqual(decision['next_run_at'], stamp('2026-01-04T08:00'))
        self.assertEqual(decision['missed_count'], 3)


class ScheduleStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / 'tower'
        patcher = patch.object(paths, 'DATA_DIR', self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = stamp('2026-01-01')

    def payload(self, **fields):
        payload = {
            'name': '实验数据巡检', 'schedule_kind': 'interval', 'interval_seconds': 60, 'timezone': 'UTC',
            'target_kind': 'session_followup', 'target_config': {'session_id': 'abc-123', 'prompt': '检查数据'},
        }
        payload.update(fields)
        if payload['schedule_kind'] != 'interval':
            payload.pop('interval_seconds')
        return payload

    def test_script_optional_cwd_validation_and_normalization(self):
        folder = self.data.parent
        file = folder / 'not-directory'
        file.write_text('x')
        for value in (str(folder), '', None):
            job = store.create_job(self.payload(target_kind='script_check',
                target_config={'script_type':'py', 'cwd':value}, script_content='print("ok")'), now=self.now)
            if value:
                self.assertEqual(job['target_config']['cwd'],value)
            else:
                self.assertNotIn('cwd',job['target_config'])
        for value in ('relative', str(folder/'missing'), str(file), str(folder)+'\0', 1, False):
            with self.subTest(value=value), self.assertRaises(store.ScheduleValidationError):
                store.create_job(self.payload(target_kind='script_check',
                    target_config={'script_type':'py','cwd':value}, script_content='print("ok")'),now=self.now)

    def test_wal_connection_and_runtime_data_dir(self):
        job = store.create_job(self.payload(), now=self.now)
        database = self.data / 'schedules.sqlite3'
        with store._connection() as conn:
            for pragma, expected in (('journal_mode', 'wal'), ('busy_timeout', 5000), ('synchronous', 1),
                                     ('foreign_keys', 1)):
                self.assertEqual(conn.execute(f'PRAGMA {pragma}').fetchone()[0], expected)
        self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)
        with patch.object(paths, 'DATA_DIR', self.data / 'other'):
            self.assertIsNone(store.get_job(job['job_id']))
        self.assertEqual(store.get_job(job['job_id']), job)

    def test_v1_database_migrates_with_existing_jobs_runs_and_partially_added_columns(self):
        self.data.mkdir()
        schema = store._SCHEMA.replace(
            ",\n    " + ", ".join(f"{key} {value}" for key, value in store._WATCH_COLUMNS.items()), "",
        ).replace(",\n    watch_trigger TEXT", "")
        with sqlite3.connect(self.data / 'schedules.sqlite3') as conn:
            conn.executescript(schema)
            fields = store._stored_job_fields(store.validate_job_payload(self.payload()))
            fields.pop('job_kind')
            legacy_id = 'sched_123456789abc'
            store._insert(conn, 'schedule_jobs', dict(fields, job_id=legacy_id, status='active',
                                                       created_at=self.now, updated_at=self.now))
            run = store._new_run(legacy_id, self.now, 'manual', 'succeeded', self.now)
            store._insert(conn, 'schedule_runs', run)
            conn.execute('ALTER TABLE schedule_jobs ADD COLUMN root_run_id TEXT')
            conn.execute('PRAGMA user_version=1')
        for _ in range(2):
            self.assertEqual(store.get_job(legacy_id)['job_kind'], 'schedule')
            self.assertEqual(store.get_run(run['run_id'])['status'], 'succeeded')
            with store._connection() as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
                self.assertTrue(set(store._WATCH_COLUMNS) <= {
                    row['name'] for row in conn.execute('PRAGMA table_info(schedule_jobs)')
                })

    def watch(self, **fields):
        return self.payload(**dict({'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 30},
                                   **fields))

    def observe_watch(self, *, script_type='sh', condition='observe', **config):
        return self.payload(
            job_kind='async_watch', target_kind='script_check',
            target_config={
                'script_type': script_type, 'condition': condition, **config,
                'escalate_target': {
                    'target_kind': 'session_followup',
                    'target_config': {'session_id': 'abc-123', 'prompt': '读取结果'},
                },
            },
        )

    def test_v2_migration_preserves_existing_chain_and_accepts_partial_migration(self):
        self.data.mkdir()
        database = self.data / 'schedules.sqlite3'
        root = 'legacy-chain'
        with sqlite3.connect(database) as conn:
            conn.executescript(store._SCHEMA + store._WATCH_SCHEMA)
            job_schema = conn.execute("SELECT sql FROM sqlite_schema WHERE name = 'schedule_jobs'").fetchone()[0]
            conn.execute('INSERT INTO schedule_watch_chains VALUES (?, ?, ?, ?)', (root, self.now + 600, 6, 2))
            conn.execute('ALTER TABLE schedule_watch_chains ADD COLUMN last_stage_sig TEXT')
            conn.execute('PRAGMA user_version=2')
        for _ in range(2):
            chain = store.watch_chain_state(root)
            self.assertEqual((chain['expires_at'], chain['max_wakeups'], chain['remaining_wakeups']),
                             (self.now + 600, 6, 4))
            self.assertEqual((chain['last_stage_sig'], chain['stalled_wakeups']), (None, 0))
            with store._connection() as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
                self.assertEqual(conn.execute(
                    "SELECT sql FROM sqlite_schema WHERE name = 'schedule_jobs'"
                ).fetchone()[0], job_schema)

    def test_stage_window_can_roll_over_until_chain_deadline(self):
        first = store.create_job(self.watch(watch_meta={'stage': '查询'}), now=self.now)
        root = first['root_run_id']
        chain = store.watch_chain_state(root)
        self.assertEqual((first['expires_at'], chain['expires_at'], chain['max_wakeups']),
                         (self.now + 14400, self.now + 28800, 8))
        woke = store.consume_watch_wakeup(first['job_id'], now=self.now + 14400, trigger='expired')
        self.assertEqual((woke['status'], woke['watch_trigger']), ('completed', 'stage_expired'))
        second = store.create_job(self.watch(root_run_id=root, watch_meta={'stage': '回测'}),
                                  now=self.now + 14401)
        self.assertEqual(second['expires_at'], self.now + 28800)
        parked = store.consume_watch_wakeup(second['job_id'], now=self.now + 28800, trigger='expired')
        self.assertEqual((parked['status'], parked['watch_meta']['paused_by']), ('paused', 'limit_expired'))
        self.assertFalse(parked['enabled'])
        self.assertIsNone(parked['next_run_at'])
        self.assertIsNone(parked['last_error'])
        [listed] = store.list_active_watches('abc-123', include_paused=True)
        self.assertEqual((listed['chain_expires_at'], listed['stalled_wakeups']), (self.now + 28800, 0))

    def test_public_job_reads_use_live_chain_budget_without_changing_mutation_rows(self):
        first = store.create_job(self.watch(watch_meta={'stage': '查询'}), now=self.now)
        store.consume_watch_wakeup(first['job_id'], now=self.now + 1)
        second = store.create_job(self.watch(root_run_id=first['root_run_id'],
                                             watch_meta={'stage': '回测'}), now=self.now + 2)
        ordinary = store.create_job(self.payload(), now=self.now + 3)
        with store._connection(write=True) as conn:
            conn.execute('UPDATE schedule_watch_chains SET stalled_wakeups = 2 WHERE root_run_id = ?',
                         (first['root_run_id'],))
            raw = store._find_job(conn, first['job_id'])
            self.assertNotIn('chain_expires_at', raw)
            self.assertNotIn('remaining_wakeups', raw)
            raw_ordinary = store._find_job(conn, ordinary['job_id'])
        self.assertEqual(store.get_job(ordinary['job_id']), raw_ordinary)
        self.assertEqual(store.list_jobs(job_kind='schedule'), [raw_ordinary])

        def check_reads(deadline, max_wakeups, stalled):
            listed = store.list_jobs(root_run_id=first['root_run_id'], job_kind='async_watch')
            self.assertEqual({job['job_id'] for job in listed}, {first['job_id'], second['job_id']})
            for job in listed + [store.get_job(first['job_id']), store.get_job(second['job_id'])]:
                self.assertEqual((job['chain_expires_at'], job['chain_wakeups'], job['stalled_wakeups'],
                                  job['max_wakeups'], job['remaining_wakeups']),
                                 (deadline, 1, stalled, max_wakeups, max_wakeups - 1))
        check_reads(self.now + 28800, 8, 2)
        extended = store.extend_watch(second['job_id'], now=self.now + 4)
        check_reads(self.now + 43200, 14, 0)
        self.assertEqual(store.get_job(first['job_id'])['expires_at'], first['expires_at'])
        self.assertEqual(store.get_job(second['job_id'])['expires_at'], extended['expires_at'])
        renamed = store.update_job(second['job_id'], {'name': '继续回测'}, now=self.now + 5)
        self.assertEqual(renamed['name'], '继续回测')

    def test_public_job_reads_preserve_watch_without_chain_record(self):
        job = store.create_job(self.watch(), now=self.now)
        with store._connection(write=True) as conn:
            conn.execute('DELETE FROM schedule_watch_chains WHERE root_run_id = ?', (job['root_run_id'],))
        self.assertEqual(store.get_job(job['job_id']), job)
        self.assertEqual(store.list_jobs(root_run_id=job['root_run_id']), [job])

    def test_first_watch_can_request_a_long_chain_or_a_shorter_explicit_cap(self):
        for fields, stage_ttl, chain_ttl in (
            ({'ttl_seconds': 43200}, 43200, 43200),
            ({'ttl_seconds': 43200, 'chain_ttl_seconds': 1200}, 1200, 1200),
            ({'chain_ttl_seconds': 86400}, 14400, 86400),
        ):
            with self.subTest(fields=fields):
                job = store.create_job(self.watch(**fields), now=self.now)
                chain = store.watch_chain_state(job['root_run_id'])
                self.assertEqual((job['expires_at'], chain['expires_at']),
                                 (self.now + stage_ttl, self.now + chain_ttl))
                store.delete_job(job['job_id'])

    def test_stalled_watch_parks_parent_and_extension_resets_stalls(self):
        for payload, threshold in ((self.observe_watch(), 2), (self.watch(), 3)):
            with self.subTest(threshold=threshold):
                payload = dict(payload, dedupe_key=f'stall-{threshold}')
                job = store.create_job(dict(payload, watch_meta={'stage': 'prepare', 'external_ids': ['a']}),
                                       now=self.now)
                root = job['root_run_id']
                same_stage = {'stage': ' prepare ', 'external_ids': ['a', 'a']}
                for turn in range(1, threshold):
                    store.consume_watch_wakeup(job['job_id'], now=self.now + turn)
                    job = store.create_job(dict(payload, root_run_id=root, watch_meta=same_stage),
                                           now=self.now + turn)
                    self.assertEqual(store.watch_chain_state(root)['stalled_wakeups'], turn)
                store.consume_watch_wakeup(job['job_id'], now=self.now + threshold)
                with self.assertRaisesRegex(store.ScheduleValidationError, '原地续等') as err:
                    store.create_job(dict(payload, root_run_id=root, watch_meta=same_stage),
                                     parent_job_id=job['job_id'], now=self.now + threshold)
                self.assertEqual(err.exception.status, 409)
                parked = store.get_job(job['job_id'])
                self.assertEqual((parked['status'], parked['watch_meta']['paused_by']), ('paused', 'limit_stalled'))
                self.assertIsNone(parked['last_error'])
                self.assertEqual(store.watch_chain_state(root)['stalled_wakeups'], threshold)
                with self.assertRaisesRegex(store.ScheduleValidationError, '已停靠'):
                    store.create_job(dict(payload, root_run_id=root, watch_meta=same_stage),
                                     now=self.now + threshold)
                self.assertIsNone(store.get_job(job['job_id'])['next_run_at'])
                with self.assertRaisesRegex(store.ScheduleValidationError, '续期'):
                    store.resume_job(job['job_id'], now=self.now + threshold)
                extended = store.extend_watch(job['job_id'], now=self.now + threshold)
                self.assertEqual((extended['status'], extended['stalled_wakeups'], extended['max_wakeups']),
                                 ('active', 0, 14))
                self.assertNotIn('paused_by', extended['watch_meta'])
                self.assertEqual(extended['watch_meta']['observe_judge_calls'], 0)

    def test_stage_change_by_task_id_resets_stalls_and_id_order_does_not(self):
        job = store.create_job(self.watch(watch_meta={'stage': 'compare', 'external_ids': ['b', 'a', 'b']}),
                               now=self.now)
        root = job['root_run_id']
        store.consume_watch_wakeup(job['job_id'], now=self.now + 1)
        job = store.create_job(self.watch(root_run_id=root, watch_meta={'stage': 'compare', 'external_ids': ['a', 'b']}),
                               now=self.now + 1)
        self.assertEqual(store.watch_chain_state(root)['stalled_wakeups'], 1)
        store.consume_watch_wakeup(job['job_id'], now=self.now + 2)
        store.create_job(self.watch(root_run_id=root, watch_meta={'stage': 'compare', 'external_ids': ['c']}),
                         now=self.now + 2)
        self.assertEqual(store.watch_chain_state(root)['stalled_wakeups'], 0)

    def test_extend_active_watch_caps_time_and_allows_more_than_twenty_total_wakeups(self):
        job = store.create_job(self.watch(ttl_seconds=80000, max_wakeups=20), now=self.now)
        extended = store.extend_watch(job['job_id'], extend_seconds=86400, extend_wakeups=20, now=self.now + 10)
        self.assertEqual((extended['status'], extended['expires_at'], extended['chain_expires_at']),
                         ('active', self.now + 86410, self.now + 86410))
        self.assertEqual((extended['next_run_at'], extended['max_wakeups']), (job['next_run_at'], 40))
        renamed = store.update_job(job['job_id'], {'name': '续期后的守望'}, now=self.now + 11)
        self.assertEqual(renamed['max_wakeups'], 40)

    def test_extend_probe_error_watch_resets_probe_failure_and_judge_budget(self):
        job = store.create_job(self.observe_watch(), now=self.now,
                               preflight_meta={'observe_judge_calls': 3})
        paused = store.consume_watch_wakeup(job['job_id'], trigger='probe_error', terminal_status='paused_error',
                                            final_error='外部查询脚本异常', now=self.now + 30)
        self.assertEqual((paused['status'], paused['consecutive_failures']), ('paused_error', 1))
        self.assertEqual(paused['watch_meta']['observe_judge_calls'], 3)
        resumed = store.extend_watch(job['job_id'], now=self.now + 31)
        self.assertEqual((resumed['status'], resumed['consecutive_failures'], resumed['last_error']),
                         ('active', 0, None))
        self.assertEqual(resumed['watch_meta']['observe_judge_calls'], 0)
        self.assertNotIn('paused_by', resumed['watch_meta'])
        self.assertGreater(resumed['next_run_at'], self.now + 31)

    def test_observe_requires_async_watch_and_rejects_pattern_and_external_metadata(self):
        payload = self.observe_watch(pattern='RUNNING')
        with self.assertRaisesRegex(store.ScheduleValidationError, 'observe 条件不接受 pattern'):
            store.create_job(payload, now=self.now)
        payload = self.observe_watch(pattern='')
        with self.assertRaisesRegex(store.ScheduleValidationError, 'observe 条件仅用于异步守望'):
            store.create_job(dict(payload, job_kind='schedule'), now=self.now)
        for watch_meta in ({'observe_judge_calls': 0}, {'other_internal_field': 1}):
            with self.assertRaisesRegex(store.ScheduleValidationError, 'watch_meta 包含无效字段'):
                store.create_job(dict(payload, watch_meta=watch_meta), now=self.now)

        job = store.create_job(payload, now=self.now)
        self.assertNotIn('pattern', job['target_config'])
        self.assertEqual(store.list_active_watches('abc-123')[0]['mode'], 'observe')
        self.assertEqual(job['watch_meta']['observe_running_states'], [])
        self.assertEqual(job['watch_meta']['observe_judge_calls'], 0)

    def test_shell_and_python_watch_scripts_cannot_discard_stderr(self):
        scripts = (
            ('sh', 'result="$(remote 2>/dev/null || true)"\nprintf "%s" "$result"\n'),
            ('py', 'import subprocess\np = subprocess.run(["remote"], stderr=subprocess.DEVNULL)\nprint(p.stderr)'),
            ('py', 'from subprocess import DEVNULL as IGNORE, Popen as launch\nlaunch(["remote"], stderr=IGNORE)'),
            ('py', 'from subprocess import DEVNULL, run\nrun(["remote"], stderr=DEVNULL)'),
        )
        for script_type, script in scripts:
            with self.subTest(script=script):
                payload = self.observe_watch(script_type=script_type, condition='exit_zero')
                with self.assertRaisesRegex(store.ScheduleValidationError, 'stderr'):
                    store.create_job(dict(payload, script_content=script), now=self.now)
                ordinary = dict(payload, job_kind='schedule', script_content=script)
                self.assertEqual(store.create_job(ordinary, now=self.now)['job_kind'], 'schedule')
        allowed = self.observe_watch()
        store.create_job(dict(allowed, script_content='command -v remote >/dev/null 2>&1\necho QUEUED'),
                         now=self.now)

    def test_observe_metadata_persists_atomically_and_resume_resets_judge_budget(self):
        payload = self.observe_watch()
        job = store.create_job(payload, now=self.now, preflight_excerpt='QUEUED', preflight_meta={
            'observe_baseline_state': 'queued', 'observe_running_states': ['queued'],
            'observe_last_state': 'queued', 'observe_judge_calls': 1, 'observe_last_verdict': 'running',
        })
        job_id = job['job_id']
        self.assertEqual(job['watch_meta']['last_check_excerpt'], 'QUEUED')
        store.record_watch_check(job_id, checked_at=self.now + 1, excerpt='RUNNING', meta_updates={
            'observe_running_states': ['queued', 'running'],
            'observe_last_state': 'running', 'observe_judge_calls': 2,
            'observe_last_verdict': 'running', 'observe_last_reason': '执行中', 'check_count': 99,
        })
        persisted = store.get_job(job_id)['watch_meta']
        self.assertEqual((persisted['check_count'], persisted['last_check_excerpt'], persisted['last_check_at']),
                         (1, 'RUNNING', self.now + 1))
        self.assertEqual((persisted['observe_running_states'], persisted['observe_judge_calls']),
                         (['queued', 'running'], 2))
        store.pause_job(job_id)
        resumed = store.resume_job(job_id, now=self.now + 2)['watch_meta']
        self.assertEqual((resumed['observe_last_verdict'], resumed['observe_last_reason'],
                          resumed['observe_judge_calls']), (None, '', 0))
        self.assertEqual((resumed['observe_baseline_state'], resumed['observe_last_state'],
                          resumed['observe_running_states']), ('queued', 'running', ['queued', 'running']))

    def test_observe_update_and_deduplicated_create_reset_only_changed_probe(self):
        payload = dict(self.observe_watch(), dedupe_key='same-query', script_content='echo QUEUED')
        preflight = {'observe_baseline_state': 'queued', 'observe_judge_calls': 1,
                     'observe_running_states': ['queued'], 'observe_last_state': 'queued'}
        job = store.create_job(payload, now=self.now, preflight_meta=preflight)
        job_id = job['job_id']
        same = store.update_job(job_id, {'name': '新标题', 'script_content': 'echo QUEUED'}, now=self.now + 1)
        self.assertEqual(same['watch_meta']['observe_baseline_state'], 'queued')
        changed = store.update_job(job_id, {'script_content': 'echo RUNNING'}, now=self.now + 2,
                                   preflight_meta={'observe_baseline_state': 'running', 'observe_judge_calls': 1})
        self.assertEqual(changed['watch_meta']['observe_baseline_state'], 'running')
        self.assertEqual(changed['watch_meta']['observe_running_states'], [])
        deduped = store.create_job(dict(payload, script_content='echo NEW'), now=self.now + 3)
        self.assertEqual(deduped['job_id'], job_id)
        self.assertIsNone(deduped['watch_meta']['observe_baseline_state'])
        regex = store.update_job(job_id, {'target_config': {'condition': 'stdout_regex', 'pattern': 'DONE'}},
                                 now=self.now + 4)
        self.assertNotIn('observe_baseline_state', regex['watch_meta'])
        observe = store.update_job(job_id, {'target_config': {'condition': 'observe'}}, now=self.now + 5)
        self.assertNotIn('pattern', observe['target_config'])
        self.assertEqual(observe['watch_meta']['observe_judge_calls'], 0)

    def queue_watch_wakeup(self, job, *, trigger='relay', terminal_status='completed', complete=True):
        jid = job['job_id']
        run = store.create_manual_run(jid, now=self.now)
        store.consume_watch_wakeup(jid, now=self.now, run_id=run['run_id'], trigger=trigger,
                                   terminal_status=terminal_status, complete=complete)
        return run['run_id']

    def test_delete_watch_refunds_only_undelivered_wakeups(self):
        job = store.create_job(self.watch(max_wakeups=2), now=self.now)
        delivered = self.queue_watch_wakeup(job, complete=False)
        store.update_run(delivered, request_id='sent')
        store.finish_run(delivered, status='succeeded', now=self.now)
        queued = self.queue_watch_wakeup(job)
        root = job['root_run_id']
        self.assertEqual(store.watch_chain_state(root)['remaining_wakeups'], 0)

        self.assertTrue(store.delete_job(job['job_id']))
        self.assertIsNone(store.get_run(queued))
        self.assertIsNone(store.get_run(delivered))
        self.assertFalse(store.delete_job(job['job_id']))
        self.assertEqual(store.watch_chain_state(root)['wakeup_count'], 1)

    def test_pause_watch_cancels_pending_run_and_restores_budget(self):
        for terminal in ('completed', 'active', 'paused_error'):
            with self.subTest(terminal=terminal):
                job = store.create_job(self.watch(max_wakeups=2), now=self.now)
                rid = self.queue_watch_wakeup(job, complete=terminal != 'active',
                    trigger='probe_error' if terminal == 'paused_error' else 'relay',
                    terminal_status='paused_error' if terminal == 'paused_error' else 'completed')
                self.assertEqual(store.get_job(job['job_id'])['status'], terminal)
                with patch.object(store.time, 'time', return_value=self.now + 5):
                    paused = store.pause_job(job['job_id'], reason='提前介入')
                    store.pause_job(job['job_id'], reason='提前介入')
                self.assertEqual((paused['status'], paused['next_run_at'], paused['wakeup_count']), ('paused', None, 0))
                self.assertFalse(paused['enabled'])
                self.assertEqual(paused['watch_meta']['paused_reason'], '提前介入')
                run = store.get_run(rid)
                self.assertEqual((run['status'], run['notify_status'], run['finished_at'], run['duration_ms'],
                                  run['summary']), ('skipped', 'suppressed_canceled', self.now + 5, 5000, '提前介入'))
                self.assertEqual(store.watch_chain_state(job['root_run_id'])['wakeup_count'], 0)
                self.assertEqual(store.resume_job(job['job_id'], now=self.now + 6)['status'], 'active')

    def test_completed_watch_with_replacement_refunds_without_taking_dedupe_key(self):
        for by_session in (False, True):
            with self.subTest(by_session=by_session):
                key = f'replacement-{by_session}'
                old = store.create_job(self.watch(dedupe_key=key), now=self.now)
                rid = self.queue_watch_wakeup(old)
                replacement = store.create_job(self.watch(dedupe_key=key, enabled=False), now=self.now + 2)
                if by_session:
                    [result] = store.pause_session_watches('abc-123', reason='用户停止', paused_by='user_stop',
                                                           now=self.now + 3)
                else:
                    result = store.pause_job(old['job_id'], reason='提前介入')
                self.assertEqual((result['job_id'], result['status'], result['wakeup_count']),
                                 (old['job_id'], 'completed', 0))
                self.assertEqual(store.get_run(rid)['notify_status'], 'suppressed_canceled')
                self.assertEqual(store.watch_chain_state(old['root_run_id'])['wakeup_count'], 0)
                self.assertEqual({key: value for key, value in store.get_job(replacement['job_id']).items()
                                  if key in replacement}, replacement)

    def test_watch_chain_limits_survive_delete_and_reject_exhausted_or_expired_registration(self):
        first = store.create_job(self.watch(ttl_seconds=60, chain_ttl_seconds=60, max_wakeups=2), now=self.now)
        root = first['root_run_id']
        self.assertEqual(root, 'watch_' + first['job_id'])
        self.assertEqual(store.consume_watch_wakeup(first['job_id'], now=self.now + 30)['remaining_wakeups'], 1)
        store.delete_job(first['job_id'])
        second = store.create_job(self.watch(root_run_id=root, delay_seconds=180, spawn_depth=9,
                                           ttl_seconds=86400, max_wakeups=20), now=self.now + 30)
        self.assertEqual((second['expires_at'], second['next_run_at'], second['max_wakeups']),
                         (self.now + 60, self.now + 60, 2))
        self.assertEqual(store.consume_watch_wakeup(second['job_id'], now=self.now + 50)['remaining_wakeups'], 0)
        self.assertIsNone(store.consume_watch_wakeup(second['job_id'], now=self.now + 51))
        self.assertEqual(store.watch_chain_state(root)['chain_wakeups'], 2)
        with self.assertRaisesRegex(store.ScheduleValidationError, '预算'):
            store.create_job(self.watch(root_run_id=root), now=self.now + 59)
        with self.assertRaisesRegex(store.ScheduleValidationError, '截止'):
            store.create_job(self.watch(root_run_id=root), now=self.now + 60)

    def test_watch_capacity_dedupe_and_manual_pause_preserve_counters(self):
        jobs = [store.create_job(self.watch(dedupe_key=f'q-{i}', ttl_seconds=120), now=self.now)
                for i in range(3)]
        self.assertEqual(store.summary_counts()['watching'], 3)
        with self.assertRaisesRegex(store.ScheduleValidationError, '3 个'):
            store.create_job(self.watch(), now=self.now)
        first = jobs[0]
        jid = first['job_id']
        store.record_watch_check(jid, checked_at=self.now + 3, excerpt='尚未就绪')
        active = store.create_job(self.watch(dedupe_key='q-0', watch_meta={'external_ids': [42]}), now=self.now + 5)
        self.assertEqual((active['job_id'], active['watch_meta']['external_ids']), (jid, ['42']))
        self.assertEqual(len(store.has_active_watch('abc-123', job_id=jid)), 1)
        self.assertEqual(len(store.pause_session_watches('abc-123', reason='人工追问', now=self.now + 10)), 3)
        updated = store.create_job(self.watch(dedupe_key='q-0', watch_meta={'summary': '改为拉取结果'}),
                                   now=self.now + 15)
        self.assertEqual((updated['job_id'], updated['status'], updated['expires_at']),
                         (jid, 'paused', self.now + 120))
        self.assertEqual(updated['watch_meta']['check_count'], 1)
        self.assertEqual(updated['watch_meta']['paused_reason'], '人工追问')
        self.assertEqual(store.list_watches_by_session()['abc-123'][0]['mode'], 'relay')
        self.assertEqual(store.list_active_watches('abc-123'), [])
        resumed = store.resume_job(jid, now=self.now + 20)
        self.assertIsNone(resumed['watch_meta']['paused_reason'])
        self.assertIsNone(resumed['watch_meta']['paused_by_user_at'])
        [listed] = store.list_jobs(job_kind='async_watch', root_run_id=first['root_run_id'])
        self.assertEqual({key: value for key, value in listed.items() if key in resumed}, resumed)

    def test_watch_armed_times_track_registration_and_explicit_handoff(self):
        self.assertEqual(store.active_watch_armed_times(), {})
        self.assertIsNone(store.session_watch_armed_at('abc-123'))
        payload = self.watch(dedupe_key='query-42', watch_meta={'handoff_at': 0})
        job = store.create_job(payload, now=self.now)
        job_id = job['job_id']
        self.assertEqual(job['watch_meta']['handoff_at'], self.now)
        legacy = store.create_job(self.watch(target_config={'session_id': 'peer-123', 'prompt': '读取结果'}),
                                  now=self.now + 1)
        legacy_meta = dict(legacy['watch_meta'])
        legacy_meta.pop('handoff_at')
        with store._connection(write=True) as conn:
            store._update_watch_metadata(conn, legacy, legacy_meta)
        newer = store.create_job(self.watch(dedupe_key='query-43'), now=self.now + 2)
        self.assertEqual(store.active_watch_armed_times(), {'abc-123': self.now + 2, 'peer-123': self.now + 1})
        self.assertEqual(store.session_watch_armed_at('abc-123'), self.now + 2)

        rearmed = store.create_job(payload, now=self.now + 3)
        self.assertEqual((rearmed['job_id'], rearmed['created_at'], rearmed['watch_meta']['handoff_at']),
                         (job_id, self.now, self.now + 3))
        self.assertEqual(store.session_watch_armed_at('abc-123'), self.now + 3)
        self.assertFalse(store.has_active_watch('abc-123', created_after=self.now + 3))
        self.assertEqual([watch['job_id'] for watch in store.has_active_watch('abc-123', armed_after=self.now + 3)],
                         [job_id])
        checked = store.record_watch_check(job_id, checked_at=self.now + 4, excerpt='排队中')
        self.assertEqual(checked['watch_meta']['handoff_at'], self.now + 3)
        self.assertFalse(store.has_active_watch('abc-123', armed_after=self.now + 4))
        with self.assertRaisesRegex(store.ScheduleValidationError, 'handoff_at'):
            store.update_job(job_id, {'watch_meta': {'handoff_at': self.now + 4}}, now=self.now + 4)

        marked = store.mark_watch_handoff(job_id, at=self.now + 5, summary='查询 42')
        self.assertEqual((marked['created_at'], marked['next_run_at']), (self.now, rearmed['next_run_at']))
        self.assertEqual((marked['watch_meta']['handoff_at'], marked['watch_meta']['summary']),
                         (self.now + 5, '查询 42'))
        self.assertEqual({key: value for key, value in store.get_job(job_id).items() if key in marked}, marked)
        marked = store.mark_watch_handoff(job_id, at=self.now + 6, summary='保留原摘要')
        self.assertEqual(marked['watch_meta']['summary'], '查询 42')
        self.assertEqual(store.pause_job(job_id)['watch_meta']['handoff_at'], self.now + 6)
        self.assertEqual(store.session_watch_armed_at('abc-123'), newer['created_at'])
        self.assertIsNone(store.mark_watch_handoff(job_id, at=self.now + 7))
        self.assertEqual(store.resume_job(job_id, now=self.now + 8)['watch_meta']['handoff_at'], self.now + 6)
        self.assertEqual(store.session_watch_armed_at('abc-123'), self.now + 6)

        with patch.object(store, '_connection', side_effect=sqlite3.OperationalError):
            self.assertEqual(store.active_watch_armed_times(), {})
            self.assertIsNone(store.session_watch_armed_at('abc-123'))

    def test_watch_metadata_accepts_only_nonnegative_finite_handoff_timestamps(self):
        self.assertEqual(store._watch_metadata({}, {'handoff_at': 1.5})['handoff_at'], 1.5)
        self.assertEqual(store._watch_metadata({'handoff_at': 0}, {})['handoff_at'], 0)
        for invalid in (True, None, '1', -1, float('inf'), float('nan')):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(store.ScheduleValidationError, 'handoff_at'):
                store._watch_metadata({'handoff_at': invalid}, {})

    def test_watch_validates_target_interval_and_budget_and_consumes_atomically(self):
        escalation = {'target_kind': 'session_followup', 'target_config': {'session_id': 's-1', 'prompt': '回访'}}
        base = self.payload(job_kind='async_watch', target_kind='script_check', interval_seconds=30,
                            target_config={'script_type': 'sh', 'condition': 'exit_zero',
                                           'escalate_target': escalation})
        for invalid in (
            {'ttl_seconds': 59}, {'ttl_seconds': 86401}, {'chain_ttl_seconds': 59}, {'chain_ttl_seconds': 86401},
            {'interval_seconds': 29}, {'interval_seconds': 3601},
            {'max_wakeups': 21}, {'target_kind': 'new_session'}, {'target_config': {'script_type': 'sh'}},
            {'created_by_session_id': 'wrong-session'},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(store.ScheduleValidationError):
                store.create_job(dict(base, **invalid), now=self.now)
        first = store.create_job(dict(base, max_wakeups=1), now=self.now)
        second = store.create_job(dict(base, root_run_id=first['root_run_id']), now=self.now)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = [first['job_id'], second['job_id']] * 4
            results = list(pool.map(lambda jid: store.consume_watch_wakeup(jid, now=self.now + 30), ids))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(store.watch_chain_state(first['root_run_id'])['remaining_wakeups'], 0)
        for job in (first, second):
            parked = store.get_job(job['job_id'])
            self.assertEqual((parked['status'], parked['watch_meta']['paused_by']), ('paused', 'limit_wakeups'))

    def test_crud_and_manual_runs(self):
        job = store.create_job(self.payload(created_by_session_id='creator'), now=self.now)
        job_id = job['job_id']
        self.assertRegex(job_id, r'^sched_[0-9a-f]{12}$')
        self.assertEqual(job['misfire_policy'], 'skip')
        self.assertEqual(job['overlap_policy'], 'queue')
        self.assertEqual(job['next_run_at'], self.now + 60)
        self.assertEqual(store.list_jobs(session_id='abc-123', status='active'), [job])
        self.assertEqual(store.list_jobs(session_id='creator'), [job])
        with patch.object(store.time, 'time', return_value=self.now + 1):
            paused = store.pause_job(job_id, reason='维护')
        self.assertEqual((paused['status'], paused['last_error']), ('paused', '维护'))
        self.assertEqual(store.summary_counts(), {'active': 0, 'paused': 1, 'paused_error': 0, 'callback_pending': 0, 'running': 0,
                                                  'watching': 0})
        changed = store.update_job(job_id, {'interval_seconds': 120, 'target_config': {'prompt': '检查新数据'}},
                                   now=self.now + 5)
        self.assertEqual(changed['target_config'], {'session_id': 'abc-123', 'prompt': '检查新数据'})
        resumed = store.resume_job(job_id, now=self.now + 135)
        self.assertEqual(resumed['next_run_at'], self.now + 240)
        self.assertIsNone(resumed['last_error'])
        manual = store.create_manual_run(job_id, now=self.now + 150)
        self.assertRegex(manual['run_id'], r'^srun_[0-9a-f]{16}$')
        self.assertEqual(manual['trigger_source'], 'manual')
        self.assertEqual(store.list_running_runs(), [manual])
        self.assertEqual(store.list_runs(job_id, limit=1), [manual])
        self.assertEqual(store.summary_counts()['running'], 1)
        self.assertEqual(store.get_job(job_id)['next_run_at'], self.now + 240)
        self.assertTrue(store.delete_job(job_id))
        self.assertIsNone(store.get_job(job_id))
        self.assertIsNone(store.get_run(manual['run_id']))
        self.assertFalse(store.delete_job(job_id))

    def test_timing_defaults_validation_and_spawn_depth(self):
        once = store.create_job(self.payload(schedule_kind='once', delay_seconds=30, spawn_depth=1), now=self.now)
        self.assertEqual((once['run_at'], once['misfire_policy'], once['notify_policy']),
                         (self.now + 30, 'run_once', 'always'))
        long = store.create_job(self.payload(interval_seconds=3600), now=self.now)
        self.assertEqual(long['misfire_policy'], 'run_latest')
        for fields in (
            {'name': ' '}, {'name': '中' * 121}, {'enabled': 1}, {'interval_seconds': 59},
            {'interval_seconds': 31536001}, {'timezone': 'invalid/zone'}, {'misfire_policy': 'repeat'},
            {'overlap_policy': 'cancel_prev'}, {'notify_policy': 'invalid'}, {'spawn_depth': 1},
            {'schedule_kind': 'once', 'delay_seconds': 5, 'spawn_depth': 2},
            {'schedule_kind': 'once', 'run_at': self.now - 60}, {'schedule_kind': 'once', 'run_at': float('nan')},
            {'schedule_kind': 'once', 'run_at': self.now + 1, 'delay_seconds': 10},
            {'schedule_kind': 'cron', 'cron_expr': '0 0 31 FEB *'},
            {'target_config': {'session_id': 'abc-123', 'prompt': ' '}},
            {'target_config': {'session_id': '../abc-123', 'prompt': 'ok'}},
            {'target_kind': 'new_session', 'target_config': {'host': 'invalid', 'cwd': str(self.data), 'prompt': 'ok'}},
            {'target_kind': 'new_session', 'target_config': {'host': 'codex', 'cwd': 'relative', 'prompt': 'ok'}},
        ):
            with self.subTest(fields=fields), self.assertRaises(store.ScheduleValidationError) as err:
                store.create_job(self.payload(**fields), now=self.now)
            self.assertEqual(err.exception.status, 400)
        with self.assertRaises(store.ScheduleValidationError):
            store.update_job(once['job_id'], {'schedule_kind': 'interval', 'interval_seconds': 60}, now=self.now)
        past = store.create_job(self.payload(schedule_kind='once', run_at=self.now - 59), now=self.now)
        self.assertEqual(past['next_run_at'], self.now - 59)
        iso = store.create_job(self.payload(schedule_kind='once', run_at='2026-01-01T08:01:00', timezone='Asia/Shanghai'),
                               now=self.now)
        self.assertEqual(iso['run_at'], self.now + 60)
        for host in ('codex', 'claude', 'antigravity', 'trae'):
            new = self.payload(target_kind='new_session', target_config={'host': host, 'cwd': str(self.data), 'prompt': 'ok'})
            self.assertEqual(store.validate_job_payload(new)['target_config']['host'], host)

    def test_managed_script_validation_io_and_cleanup(self):
        config = {
            'script_type': 'python', 'condition': 'stdout_regex', 'pattern': '告警|FAIL',
            'timeout_seconds': 600, 'script_content': 'print("测试")\n',
            'escalate_target': {'target_kind': 'session_followup',
                                'target_config': {'session_id': 'abc-123', 'prompt': '分析异常'}},
        }
        job = store.create_job(self.payload(target_kind='script_check', target_config=config, overlap_policy='cancel_prev'),
                               now=self.now)
        job_id = job['job_id']
        file = self.data / 'schedules' / 'scripts' / job_id / 'check.py'
        self.assertEqual(job['notify_policy'], 'on_trigger')
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o700)
        self.assertEqual(store.read_managed_script(job_id, 'py'), config['script_content'])
        self.assertEqual(store.get_job(job_id, include_script=True)['script_content'], config['script_content'])
        self.assertNotIn('script_content', store.get_job(job_id)['target_config'])
        shell = store.write_managed_script(job_id, 'sh', 'x' * (128 * 1024))
        self.assertEqual(shell.stat().st_size, 128 * 1024)
        with self.assertRaises(store.ScheduleValidationError):
            store.write_managed_script(job_id, 'sh', '中' * (128 * 1024))
        for invalid in (dict(config, timeout_seconds=4), dict(config, timeout_seconds=601), dict(config, pattern='['),
                        dict(config, condition='stdout_regex', pattern=None), dict(config, condition='bad'),
                        dict(config, escalate_target={'target_kind': 'script_check', 'target_config': config})):
            with self.subTest(invalid=invalid), self.assertRaises(store.ScheduleValidationError):
                store.create_job(self.payload(target_kind='script_check', target_config=invalid), now=self.now)
        self.assertTrue(store.delete_job(job_id))
        self.assertFalse(file.parent.exists())

    def test_script_rejects_traversal_and_symlink(self):
        for bad in ('../escape', 'sched_aabbccddeeff/../x', 'sched_aabbccddEEFF', 'sched_aabbccddeeff\n'):
            with self.subTest(bad=bad):
                with self.assertRaises(store.ScheduleValidationError):
                    store.write_managed_script(bad, 'sh', 'x')
                with self.assertRaises(store.ScheduleValidationError):
                    store.read_managed_script(bad, 'sh')
                with self.assertRaises(store.ScheduleValidationError):
                    store.delete_managed_scripts(bad)
        outside = self.data.parent / 'other-dir'
        outside.mkdir()
        marker = outside / 'check.sh'
        marker.write_text('outside', encoding='utf-8')
        file = store.write_managed_script('sched_aabbccddeeff', 'sh', 'inside')
        file.unlink()
        file.symlink_to(marker)
        with self.assertRaises(store.ScheduleValidationError):
            store.read_managed_script('sched_aabbccddeeff', 'sh')
        store.write_managed_script('sched_aabbccddeeff', 'sh', 'updated')
        self.assertFalse(file.is_symlink())
        self.assertEqual(marker.read_text(encoding='utf-8'), 'outside')
        job_link = file.parent.with_name('sched_001122334455')
        job_link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(store.ScheduleValidationError):
            store.write_managed_script(job_link.name, 'sh', 'blocked')
        with self.assertRaises(store.ScheduleValidationError):
            store.delete_managed_scripts(job_link.name)
        self.assertEqual(marker.read_text(encoding='utf-8'), 'outside')

    def test_claim_atomic_under_concurrency_and_database_uniqueness(self):
        job = store.create_job(self.payload(), now=self.now)
        due = self.now + 60
        gate = threading.Barrier(10)

        def claim():
            gate.wait(timeout=5)
            return store.claim_due_jobs(due)

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(lambda _: claim(), range(10)))
        claimed = [run for runs, _ in results for _, run in runs]
        self.assertEqual(len(claimed), 1)
        self.assertFalse(any(recorded for _, recorded in results))
        self.assertEqual(store.list_runs(job['job_id']), claimed)
        self.assertEqual(store.get_job(job['job_id'])['next_run_at'], due + 60)
        with store._connection(write=True) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("""
                    INSERT INTO schedule_runs(run_id, job_id, scheduled_for, trigger_source, idempotency_key, status, started_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, ('srun_0000000000000000', job['job_id'], due, 'misfire', claimed[0]['idempotency_key'], 'running', due))

    def test_claim_records_misses_and_overlaps_then_advances(self):
        missed = store.create_job(self.payload(schedule_kind='once', delay_seconds=1, misfire_grace_seconds=60),
                                  now=self.now)
        skipped = store.create_job(self.payload(), now=self.now)
        claimed, records = store.claim_due_jobs(self.now + 180)
        self.assertFalse(claimed)
        self.assertEqual({job['job_id']: run['status'] for job, run in records},
                         {missed['job_id']: 'missed', skipped['job_id']: 'skipped'})
        missed = store.get_job(missed['job_id'])
        self.assertEqual((missed['status'], missed['enabled'], missed['next_run_at']), ('completed', False, None))
        job = store.create_job(self.payload(overlap_policy='skip'), now=self.now + 180)
        claimed, records = store.claim_due_jobs(self.now + 240)
        self.assertEqual(len(claimed), 2)
        self.assertEqual(records, [])
        claimed, records = store.claim_due_jobs(self.now + 300)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(records[0][0]['job_id'], job['job_id'])
        self.assertEqual(records[0][1]['status'], 'skipped')
        self.assertIsNotNone(records[0][1]['finished_at'])

    def test_claim_rolls_back_next_run_when_ledger_write_fails(self):
        job = store.create_job(self.payload(), now=self.now)
        with patch.object(store, '_insert', side_effect=sqlite3.OperationalError('insert failed')):
            with self.assertRaises(sqlite3.OperationalError):
                store.claim_due_jobs(job['next_run_at'])
        self.assertEqual(store.get_job(job['job_id']), job)
        self.assertEqual(store.list_runs(job['job_id']), [])
        self.assertEqual(len(store.claim_due_jobs(job['next_run_at'])[0]), 1)

    def test_failure_pause_idempotent_finish_and_resume_reset(self):
        job = store.create_job(self.payload(max_consecutive_failures=2), now=self.now)
        job_id = job['job_id']
        first = store.create_manual_run(job_id, now=self.now + 1)
        store.update_run(first['run_id'], request_id='request', target_session_id='target')
        result = store.finish_run(first['run_id'], status='failed', error='first', now=self.now + 2)
        self.assertEqual(result['request_id'], 'request')
        self.assertEqual(result['duration_ms'], 1000)
        self.assertFalse(result['auto_paused'])
        again = store.finish_run(first['run_id'], status='failed', error='retry result', now=self.now + 3)
        self.assertEqual(again['error'], 'first')
        self.assertEqual(store.get_job(job_id)['consecutive_failures'], 1)
        second = store.create_manual_run(job_id, now=self.now + 3)
        result = store.finish_run(second['run_id'], status='failed', error='second', now=self.now + 4)
        self.assertTrue(result['auto_paused'])
        paused = store.get_job(job_id)
        self.assertEqual((paused['status'], paused['enabled'], paused['last_error']), ('paused_error', False, 'second'))
        self.assertEqual(store.summary_counts()['paused_error'], 1)
        restored = store.resume_job(job_id, now=self.now + 121)
        self.assertEqual(restored['next_run_at'], self.now + 180)
        self.assertEqual((restored['status'], restored['consecutive_failures'], restored['last_error']), ('active', 0, None))
        failure = store.create_manual_run(job_id, now=self.now + 122)
        store.finish_run(failure['run_id'], status='failed', error='reset by success', now=self.now + 123)
        success = store.create_manual_run(job_id, now=self.now + 124)
        store.finish_run(success['run_id'], status='triggered', triggered_condition=True, now=self.now + 125)
        self.assertEqual(store.get_job(job_id)['consecutive_failures'], 0)
        self.assertEqual(store.get_job(job_id)['last_run_status'], 'triggered')

    def test_once_completes_after_scheduled_finish_but_not_after_trial(self):
        job = store.create_job(self.payload(schedule_kind='once', delay_seconds=25), now=self.now)
        job_id = job['job_id']
        manual = store.create_manual_run(job_id, now=self.now + 1)
        store.finish_run(manual['run_id'], status='succeeded', now=self.now + 2)
        self.assertEqual(store.get_job(job_id)['status'], 'active')
        claimed, _ = store.claim_due_jobs(self.now + 25)
        claimed_job, run = claimed[0]
        self.assertIsNone(claimed_job['next_run_at'])
        self.assertEqual(claimed_job['status'], 'active')
        self.assertEqual(store.claim_due_jobs(self.now + 25), ([], []))
        store.finish_run(run['run_id'], status='succeeded', summary='done', now=self.now + 28)
        job = store.get_job(job_id)
        self.assertEqual((job['status'], job['enabled'], job['last_run_status']), ('completed', False, 'succeeded'))
        self.assertEqual(store.get_run(run['run_id'])['summary'], 'done')
        self.assertEqual(store.list_running_runs(), [])
        with self.assertRaises(store.ScheduleValidationError):
            store.resume_job(job_id, now=self.now + 30)
        job = store.update_job(job_id, {'delay_seconds': 10}, now=self.now + 30)
        self.assertEqual(job['status'], 'paused')
        self.assertEqual(store.resume_job(job_id, now=self.now + 31)['next_run_at'], self.now + 40)

    def test_rescheduled_once_stays_active_until_both_claimed_runs_finish(self):
        job = store.create_job(self.payload(schedule_kind='once', delay_seconds=5), now=self.now)
        job_id = job['job_id']
        first = store.claim_due_jobs(self.now + 5)[0][0][1]
        store.update_job(job_id, {'delay_seconds': 5}, now=self.now + 6)
        second = store.claim_due_jobs(self.now + 11)[0][0][1]
        store.finish_run(first['run_id'], status='succeeded', now=self.now + 12)
        self.assertEqual(store.get_job(job_id)['status'], 'active')
        store.finish_run(second['run_id'], status='succeeded', now=self.now + 13)
        self.assertEqual(store.get_job(job_id)['status'], 'completed')


if __name__ == '__main__':
    unittest.main()
