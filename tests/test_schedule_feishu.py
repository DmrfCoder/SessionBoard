"""Schedule notifications use bounded cards and the existing bound channels, without network."""
from datetime import datetime
import json
from pathlib import Path
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.integrations.channel import Delivery, Notice
from tatai.integrations.feishu import cards
from tatai.integrations.feishu.channel import FeishuChannel, render
from tatai.integrations.feishu.relay_channel import RelayFeishuChannel
from tatai.integrations.feishu.service import FeishuService


class ScheduleCardTests(unittest.TestCase):
    def test_status_colors(self):
        for status, color in [('succeeded', 'green'), ('triggered', 'orange'), ('failed', 'red'),
                              ('auto_paused', 'red'), ('missed', 'grey'), ('skipped', 'grey'),
                              ('canceled', 'grey')]:
            with self.subTest(status=status):
                card = render(Notice('schedule', {'status': status, 'job_name': '每日检查'}))
                self.assertEqual(card['schema'], '2.0')
                self.assertEqual(card['header']['template'], color)
                self.assertTrue(card['body']['elements'])

    def test_dynamic_text_is_plain_bounded_and_links_safe(self):
        data = dict(status='failed', job_name='<at id=all>\x1b[31m任务', summary='😀' * 50000,
                    error='😀' * 50000, stdout_tail='😀' * 50000, stderr_tail='😀' * 50000,
                    target_kind='script_check', trigger_source='misfire', scheduled_for=1700000000,
                    duration_ms=0, exit_code=0, auto_paused=True, next_run_at=1700003600,
                    session_id='s1', url='https://jofun.net/tower/?task=s1')
        card = render(Notice('schedule', data))
        self.assertLess(len(json.dumps(card).encode()), 30000)
        self.assertNotIn('\x1b', json.dumps(card))
        texts = [e['text']['content'] for e in card['body']['elements'] if e['tag'] == 'div']
        self.assertTrue(any('退出码：0' in t for t in texts))
        self.assertTrue(any('下次触发' in t for t in texts))
        button = card['body']['elements'][-1]['columns'][0]['elements'][0]
        self.assertEqual(button['text']['content'], '打开会话')
        for url in ['javascript:alert(1)', 'https://example.com/\nwrong', 'https://example.com/' + 'x' * 3000]:
            bad = cards.schedule_card(dict(data, url=url))
            self.assertFalse(any(e['tag'] == 'column_set' for e in bad['body']['elements']))
        home = cards.schedule_card({'url': 'https://jofun.net/tower/'})
        self.assertEqual(home['body']['elements'][-1]['columns'][0]['elements'][0]['text']['content'], '打开看板')

    def test_direct_and_shared_channels_dispatch_same_card(self):
        notice = Notice('schedule', {'job_name': '巡检', 'status': 'succeeded'})
        api = Mock()
        api.send_card.return_value = 'om_direct'
        direct = object.__new__(FeishuChannel)
        direct.config = SimpleNamespace(recipient=SimpleNamespace(id_type='open_id', id='ou_fake'))
        direct.api = api
        self.assertEqual(direct.deliver(notice, 'sched:r1').message_id, 'om_direct')
        self.assertEqual(api.send_card.call_args.args[2], cards.schedule_card(notice.data))
        relay = object.__new__(RelayFeishuChannel)
        relay._rpc = Mock(return_value={'message_id': 'om_shared'})
        self.assertEqual(relay.deliver(notice, 'sched:r1').message_id, 'om_shared')
        payload = relay._rpc.call_args.args[0]
        self.assertEqual(payload['card'], cards.schedule_card(notice.data))
        self.assertEqual(payload['idempotency_key'], 'sched:r1')

    def test_schedule_times_use_the_job_timezone(self):
        card = cards.schedule_card({
            'scheduled_for': 1700000000.25, 'next_run_at': 1700003600, 'timezone': 'Asia/Shanghai',
        })
        body = json.dumps(card, ensure_ascii=False)
        self.assertIn('触发时间：2023-11-15 06:13:20', body)
        self.assertIn('下次触发：2023-11-15 07:13:20', body)
        self.assertNotIn('1700000000.25', body)
        self.assertNotIn('1700003600', body)

    def test_schedule_times_preserve_formatted_strings(self):
        card = cards.schedule_card({
            'scheduled_for': '2023-11-15 06:13:20', 'next_run_at': '2023-11-15 07:13:20', 'timezone': 'UTC',
        })
        body = json.dumps(card, ensure_ascii=False)
        self.assertIn('触发时间：2023-11-15 06:13:20', body)
        self.assertIn('下次触发：2023-11-15 07:13:20', body)

    def test_schedule_times_fall_back_to_local_timezone(self):
        expected = datetime.fromtimestamp(1700000000, tz=datetime.now().astimezone().tzinfo)
        for hints in ({}, {'timezone': 'Invalid/Zone'}):
            with self.subTest(hints=hints):
                card = cards.schedule_card({'scheduled_for': 1700000000, **hints})
                self.assertIn(f'触发时间：{expected:%Y-%m-%d %H:%M:%S}', json.dumps(card, ensure_ascii=False))

    def test_unformattable_schedule_times_remain_bounded_text(self):
        for value in (True, float('inf'), float('nan'), 10**100):
            with self.subTest(value=value):
                self.assertEqual(cards._schedule_time(value, 'UTC'), cards.clip(value, 80))


class ScheduleServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = object.__new__(FeishuService)
        self.service.board = SimpleNamespace(relay_settings=lambda: {'enabled': True, 'relay_url': 'wss://jofun.net/tower'})
        self.service._lock = threading.RLock()
        self.service._settings = {'enabled': True, 'mode': 'custom'}
        self.channel = Mock()
        self.channel.deliver.return_value = Delivery('feishu', 'om_fake')
        self.service._channel = self.channel
        self.job = {'job_id': 'sched_0123456789ab', 'name': '每日巡检', 'target_kind': 'script_check'}
        self.run = {'run_id': 'srun_0123456789abcdef', 'status': 'succeeded', 'summary': '正常'}

    def send(self, **kwargs):
        return self.service.send_schedule_notice(self.job, self.run, **kwargs)

    def test_schedule_notice_passes_job_timezone_to_card(self):
        self.job['timezone'] = 'Asia/Shanghai'
        self.run['scheduled_for'] = 1700000000.25
        self.assertEqual(self.send(), 'sent')
        notice = self.channel.deliver.call_args.args[0]
        self.assertEqual(notice.data['timezone'], 'Asia/Shanghai')
        self.assertIn('触发时间：2023-11-15 06:13:20', json.dumps(render(notice), ensure_ascii=False))

    def test_watch_exit_and_timeout_notice_keep_external_task_context(self):
        self.job.update(job_kind='async_watch', created_by_session_id='s1',
                        watch_meta={'external_ids': ['TQS-42', 'TQS-43'], 'summary': '离线查询'})
        self.assertEqual(self.send(), 'skipped')
        for trigger, status, label in (('ready', 'succeeded', '异步守望完成'),
                                       ('expired', 'succeeded', '异步守望到期兜底'),
                                       ('relay', 'failed', '异步守望异常')):
            with self.subTest(trigger=trigger):
                self.run.update(watch_trigger=trigger, status=status, triggered_condition=True)
                self.assertEqual(self.send(), 'sent')
                notice = self.channel.deliver.call_args.args[0]
                card = render(notice)
                self.assertIn(label, card['header']['title']['content'])
                serialized = json.dumps(card, ensure_ascii=False)
                self.assertIn('TQS-42、TQS-43', serialized)
                self.assertIn('离线查询', serialized)
                self.assertEqual(notice.data['session_id'], 's1')
        self.channel.reset_mock()
        self.run['notify_status'] = 'suppressed_handoff'
        self.assertEqual(self.send(), 'suppressed_handoff')
        self.channel.deliver.assert_not_called()

    def test_acked_callback_suppresses_notice(self):
        self.run['notify_status'] = 'suppressed_acked'
        self.assertEqual(self.send(), 'suppressed_acked')
        self.channel.deliver.assert_not_called()

    def test_dead_letter_notice_optional_and_idempotent(self):
        self.job.update(job_kind='async_watch', notify_policy='on_error', created_by_session_id='s1')
        self.run.update(status='callback_dead_letter', callback_event_id='wevt_0123456789abcdef')
        self.assertEqual(self.send(), 'sent')
        self.assertEqual(self.channel.deliver.call_args.kwargs['idempotency_key'],
                         'watch-dead-letter:wevt_0123456789abcdef')
        self.service._settings['enabled'] = False
        self.assertEqual(self.send(), 'disabled')
        self.service._settings['enabled'] = True
        self.assertEqual(self.send(quiet_silent=True), 'suppressed_quiet')
        self.job['notify_policy'] = 'never'
        self.assertEqual(self.send(), 'skipped')

    def test_policy_matrix(self):
        expected = {
            'never': set(), 'always': {'succeeded', 'triggered', 'failed', 'missed', 'canceled'},
            'on_error': {'failed', 'missed'}, 'on_trigger': {'triggered', 'failed', 'missed'},
        }
        for policy, statuses in expected.items():
            for status in ('succeeded', 'triggered', 'failed', 'missed', 'skipped', 'canceled'):
                with self.subTest(policy=policy, status=status):
                    self.job['notify_policy'] = policy
                    self.run['status'] = status
                    self.channel.reset_mock()
                    self.assertEqual(self.send(), 'sent' if status in statuses else 'skipped')
                    self.assertEqual(self.channel.deliver.call_count, int(status in statuses))
        self.job['notify_policy'] = 'on_trigger'
        self.run.update(status='succeeded', triggered_condition=True)
        self.assertEqual(self.send(), 'sent')

    def test_auto_pause_overrides_filter_but_not_never_or_quiet(self):
        for policy in ('always', 'on_error', 'on_trigger'):
            self.job['notify_policy'] = policy
            self.run['status'] = 'skipped'
            self.assertEqual(self.send(auto_paused=True), 'sent')
            self.assertEqual(self.send(auto_paused=True, quiet_silent=True), 'suppressed_quiet')
        self.job['notify_policy'] = 'never'
        self.assertEqual(self.send(auto_paused=True), 'skipped')

    def test_disabled_or_unbound_zero_delivery(self):
        self.service._settings['enabled'] = False
        self.assertEqual(self.send(), 'disabled')
        self.channel.deliver.assert_not_called()
        self.service._settings['enabled'] = True
        relay = object.__new__(RelayFeishuChannel)
        relay.bound = False
        relay.deliver = Mock()
        self.service._channel = relay
        self.assertEqual(self.send(), 'disabled')
        relay.deliver.assert_not_called()
        self.service._channel = None
        self.assertEqual(self.send(), 'disabled')

    def test_shared_bound_and_custom_send_idempotency_and_urls(self):
        for mode in ('shared', 'custom'):
            self.service._settings['mode'] = mode
            ch = self.channel
            if mode == 'shared':
                ch = object.__new__(RelayFeishuChannel)
                ch.bound = True
                ch.deliver = Mock(return_value=Delivery('feishu', 'om_shared'))
            self.service._channel = ch
            self.run['target_session_id'] = 's1'
            self.assertEqual(self.send(), 'sent')
            args, kwargs = ch.deliver.call_args
            self.assertEqual(args[0].kind, 'schedule')
            self.assertEqual(args[0].data['url'], 'https://jofun.net/tower/?task=s1')
            self.assertEqual(kwargs['idempotency_key'], 'sched:' + self.run['run_id'])
        self.service._channel = self.channel
        self.run.pop('target_session_id')
        self.assertEqual(self.send(), 'sent')
        self.assertEqual(self.channel.deliver.call_args.args[0].data['url'], 'https://jofun.net/tower/')
        self.assertEqual(self.send(target_url='https://example.com/check'), 'sent')
        self.assertEqual(self.channel.deliver.call_args.args[0].data['url'], 'https://example.com/check')

    def test_send_failure_is_scrubbed_and_does_not_raise(self):
        self.channel.deliver.side_effect = RuntimeError('access_token=secret-token-value')
        with self.assertLogs('tatai.integrations.feishu', level='WARNING') as logs:
            self.assertEqual(self.send(), 'failed')
        self.assertNotIn('secret-token-value', '\n'.join(logs.output))

    def test_quiet_skips_even_channel_lookup(self):
        with patch.object(self.service, '_ready_channel', side_effect=AssertionError('must not lookup')):
            self.assertEqual(self.send(quiet_silent=True), 'suppressed_quiet')
        self.channel.deliver.assert_not_called()


if __name__ == '__main__':
    unittest.main()
