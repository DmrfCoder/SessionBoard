"""Isolated source publishing: real crypto, source protocol and CQRS read contracts."""
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.remote import broker_crypto as bc, envelope
from tatai.remote.agent import (AgentConnector, BrokerReady, BrokerDemandChanged, BrokerPullRequested,
                                DeviceRecord, MemoryDeviceRegistry, SessionOpened, ShareSessionOpened)
from tatai.remote.broker_publisher import BrokerPublisher, BrokerKeyStore
from tatai.remote.constants import BrokerKind as K, BrokerScope, BrokerStatus, EnvelopeType as E, ErrorCode
from tatai.remote.keys import Identity
from tatai.remote.schedule import DirectionKeys, TrafficKeys
from tatai.remote.session import SecureSession, ChannelKeyReceived
from tatai.remote.share_store import ShareScope
from tatai.remote.storage import StorageError

SID = '0f8fad5b-d9cb-469f-a165-70867728950e'
SID2 = '0f8fad5b-d9cb-469f-a165-70867728950f'
A = b'a' * 32


class KeyStoreTest(unittest.TestCase):
    def test_private_atomic_persistence_and_independent_rotation(self):
        with tempfile.TemporaryDirectory() as home:
            store = BrokerKeyStore(home)
            owner, share = store.get(), store.get('share:test')
            self.assertEqual(os.stat(store.path).st_mode & 0o777, 0o600)
            rotated = store.rotate()
            self.assertEqual(rotated.key_epoch, owner.key_epoch + 1)
            self.assertNotEqual(rotated.channel_key, owner.channel_key)
            again = BrokerKeyStore(home)
            self.assertEqual(again.get(), rotated)
            self.assertEqual(again.get('share:test'), share)
            self.assertFalse(list(Path(home, 'relay').glob('*.tmp')))

    def test_bad_or_unsafe_file_refused(self):
        with tempfile.TemporaryDirectory() as home:
            store = BrokerKeyStore(home)
            store.get()
            Path(store.path).write_text('{"format":99}')
            with self.assertRaises(StorageError):
                BrokerKeyStore(home)
            os.chmod(store.path, 0o644)
            with self.assertRaises(StorageError):
                BrokerKeyStore(home)

    def test_failed_rotation_does_not_advertise_new_key(self):
        with tempfile.TemporaryDirectory() as home:
            store = BrokerKeyStore(home)
            old = store.get()
            with patch('tatai.remote.broker_publisher.write_private_file', side_effect=StorageError('failure', home)):
                with self.assertRaises(StorageError):
                    store.rotate()
            self.assertEqual(store.get(), old)


class Source:
    agent_id = A
    broker_enabled = True
    link_state = 'ready'
    def __init__(self):
        self.sent = []
        self.grants = []
        self.channel_keys = []
        self.purges = []
        self.errors = []
        self.owners = {1, 2, 3, 4, 5}
        self.shares = {}
    def active_owner_conn_ids(self):
        return tuple(self.owners)
    def active_share_conn_ids(self, share_id=None):
        return tuple(i for i, s in self.shares.items() if share_id is None or s.share_id == share_id)
    def grant_broker_channel(self, cid, channel):
        self.grants.append((cid, channel))
        return True
    def send_channel_key(self, *args):
        self.channel_keys.append(args)
    def send_broker_pub(self, *args):
        self.sent.append(args)
        return True
    def send_broker_purge(self, *args):
        self.purges.append(args)
    def send_broker_pull_err(self, *args):
        self.errors.append(args)


class Board:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions = {SID: {'session_id': SID}, SID2: {'session_id': SID2}}
        self.events = threading.Condition()
        self.event_seq = 0
        self.listeners = set()
    def register_event_listener(self, cb):
        self.listeners.add(cb)
    def unregister_event_listener(self, cb):
        self.listeners.discard(cb)


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source, self.board = Source(), Board()
        self.source.owners.clear()
        self.reads = Counter()
        self.payloads = {'board:sessions': {'sessions': [
            {'session_id': SID, 'status': 'running'}, {'session_id': SID2, 'status': 'idle', 'unread': True}],
            'sessions_rev': '1', 'board_seq': 0}, 'board:summary': {'count': 2},
            'board:approvals': {'approvals': []},
            'share:session': {'session': {'session_id': SID}},
            'share:messages': {'messages': []}, 'share:meta': {'session_id': SID}}
        self.stamps = Counter()
        self.publisher = BrokerPublisher(self.source, self.board, self.temp.name, 'token',
                                          reader=self.read, stamp_reader=lambda t, s: self.stamps[t])
        self.publisher.on_event(BrokerReady(True))
        self.source.owners.update({1, 2, 3, 4, 5})
        for cid in self.source.owners:
            self.publisher.on_event(SessionOpened(cid, b'd' * 32, 3))
        self.channel = self.publisher._channels[bc.owner_channel_id(A)]
        self.publisher._refresh_index()

    def read(self, topic, scope):
        self.reads[topic] += 1
        return self.payloads.get(topic, {'messages': []} if topic.endswith(':messages') else {'session_id': SID})

    def demand(self, topic, count=5, channel=None):
        channel = channel or self.channel
        tid = bc.topic_id_for(channel.key.channel_key, topic)
        self.publisher.on_event(BrokerDemandChanged(channel.id, count, [tid] if count else []))
        return tid

    def decode(self, publication, key=None):
        cid, tid, seq, epoch, kind, blob = publication
        key = key or self.publisher._channels[cid].key.channel_key
        return json.loads(bc.open_broker_blob(key, A, cid, tid, epoch, seq, kind, blob))

    def test_five_consumers_one_ciphertext_and_no_read_without_demand(self):
        self.publisher.flush_once()
        self.assertFalse(self.source.sent)
        self.assertFalse(self.reads)
        self.demand('board:summary')
        self.publisher.flush_once()
        self.assertEqual(len(self.source.sent), 1)
        self.assertEqual(self.decode(self.source.sent[0]), {'count': 2})
        self.demand('board:summary', 20)
        self.publisher.flush_once()
        self.assertEqual(len(self.source.sent), 1)
        self.assertEqual(self.reads['board:summary'], 1)
        self.demand('board:summary', 0)
        self.publisher.board_changed()
        self.publisher.flush_once()
        self.assertEqual(len(self.source.sent), 1)
        self.assertTrue(self.publisher.metrics()['sleeping'])

    def test_precise_change_reads_only_target_and_top_level_not_background_meta(self):
        names = ['board:summary', 'board:sessions', 'board:approvals',
                 'session:' + SID + ':meta', 'session:' + SID2 + ':meta']
        tids = [bc.topic_id_for(self.channel.key.channel_key, name) for name in names]
        self.publisher.on_event(BrokerDemandChanged(self.channel.id, 5, tids))
        self.publisher.flush_once()
        self.assertEqual(len(self.channel.hot), 1)
        self.assertTrue(all(self.channel.topics[t].name.endswith(':messages') for t in self.channel.hot))
        self.reads.clear()
        self.stamps['session:' + SID + ':messages'] += 1
        self.publisher.board_changed(42, changed_sids=[SID])
        self.publisher.flush_once()
        self.assertEqual(set(self.reads), set(names[:4]))
        self.assertEqual(self.reads['session:' + SID2 + ':messages'], 0)
        self.assertEqual(self.reads['session:' + SID2 + ':meta'], 0)

    def sent_names(self):
        return [self.publisher._index[item[0], item[1]][1].name for item in self.source.sent]

    def test_running_background_has_zero_message_reads_or_publications(self):
        for status in ('running', 'starting', 'launching'):
            with self.subTest(status=status):
                self.payloads['board:sessions'] = {'sessions': [
                    {'session_id': SID, 'status': status, 'unread': True}], 'sessions_rev': status}
                self.demand('board:sessions')
                self.publisher.board_changed({SID})
                self.publisher.flush_once()
                self.assertEqual(self.channel.hot, set())
        self.assertFalse(any(name.endswith(':messages') for name in self.reads))
        self.assertFalse(any(name.endswith(':messages') for name in self.sent_names()))

    def test_final_reply_precedes_completed_list_across_two_turns(self):
        name = 'session:' + SID + ':messages'
        self.payloads['board:sessions'] = {'sessions': [
            {'session_id': SID, 'status': 'running'}], 'sessions_rev': 'running-1'}
        self.demand('board:sessions')
        self.publisher.flush_once()
        for turn in (1, 2):
            with self.subTest(turn=turn):
                self.source.sent.clear()
                self.payloads[name] = {'messages': [{'text': 'final-' + str(turn)}]}
                self.stamps[name] += 1
                self.payloads['board:sessions'] = {'sessions': [
                    {'session_id': SID, 'status': 'completed', 'unread': turn == 1}],
                    'sessions_rev': 'completed-' + str(turn)}
                self.publisher.board_changed({SID})
                self.publisher.flush_once()
                self.assertEqual(self.sent_names(), [name, 'board:sessions'])
                self.assertEqual(self.decode(self.source.sent[0]), self.payloads[name])
                tid = bc.topic_id_for(self.channel.key.channel_key, name)
                self.assertIsNotNone(self.channel.topics[tid].payload_hash)
                self.source.sent.clear()
                self.reads.clear()
                self.payloads['board:sessions'] = {'sessions': [
                    {'session_id': SID, 'status': 'running', 'unread': True}],
                    'sessions_rev': 'running-' + str(turn + 1)}
                self.stamps[name] += 1
                self.publisher.board_changed({SID})
                self.publisher.flush_once()
                self.assertEqual(self.sent_names(), ['board:sessions'])
                self.assertEqual(self.reads[name], 0)
                self.assertEqual(self.channel.hot, set())

    def test_waiting_human_final_reply_precedes_list(self):
        name = 'session:' + SID + ':messages'
        for flag in ('needs_input', 'needs_approval', 'awaiting'):
            with self.subTest(flag=flag):
                self.payloads['board:sessions'] = {'sessions': [
                    {'session_id': SID, 'status': 'running', flag: True}],
                    'sessions_rev': flag}
                self.payloads[name] = {'messages': [{'text': flag}]}
                self.stamps[name] += 1
                self.demand('board:sessions')
                self.publisher.board_changed({SID})
                self.source.sent.clear()
                self.publisher.flush_once()
                self.assertEqual(self.sent_names(), [name, 'board:sessions'])

    def test_watched_messages_then_final_reply_then_list_then_other_topics(self):
        watched = 'session:' + SID + ':messages'
        final = 'session:' + SID2 + ':messages'
        names = [watched, 'board:sessions', 'board:summary']
        self.publisher.on_event(BrokerDemandChanged(self.channel.id, 1, [
            bc.topic_id_for(self.channel.key.channel_key, name) for name in names]))
        self.publisher.flush_once()
        self.assertEqual(self.sent_names(), [watched, final, 'board:sessions', 'board:summary'])

    def test_hot_priority_and_team_running_exclusions(self):
        rows = [
            {'session_id': SID, 'status': 'running'},
            {'session_id': SID2, 'status': 'idle', 'unread': True, 'updated_at': 100},
            {'session_id': 'human', 'status': 'running', 'needs_approval': True},
            {'session_id': 'team-running', 'status': 'completed', 'unread': True,
             'team': {'enabled': True, 'status': 'running'}},
            {'session_id': 'paused', 'status': 'completed', 'team': {'enabled': True,
             'status': 'paused_checkpoint'}},
            {'session_id': 'fused', 'status': 'idle', 'team': {'enabled': True,
             'final_gate_state': {'status': 'fuse_warning'}}},
            {'session_id': 'archived', 'archived': True, 'unread': True},
            {'session_id': 'integrator', 'is_repo_integrator': True, 'unread': True},
        ]
        old = {'sessions': [{'session_id': SID, 'status': 'running'}]}
        rows[0]['status'] = 'completed'
        self.publisher.max_hot_sessions = 4
        hot, changed = self.publisher._select_hot(self.channel, {'sessions': rows}, old)
        chosen = {self.channel.topics[tid].name.split(':')[1] for tid in hot}
        self.assertEqual(chosen, {'human', 'paused', 'fused', SID})
        self.assertIn(SID, changed)
        self.assertFalse(BrokerPublisher._is_actively_running(rows[2]))

    def run_with_clock(self, on_flush, on_pull=None):
        publisher = self.publisher
        clock = [100.0]
        class Condition:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def notify_all(self):
                pass
            def wait(self, timeout=None):
                if timeout is None:
                    raise AssertionError('worker slept without scheduled work')
                clock[0] += timeout
        flush = publisher.flush_once
        drain = publisher._drain_pulls
        times, pulls = [], []
        def batch():
            times.append(clock[0])
            flush()
            on_flush(len(times), clock[0])
        def pull(generation):
            if publisher._pulls:
                pulls.append(clock[0])
                if on_pull:
                    on_pull(clock[0])
            return drain(generation)
        with patch.object(publisher, '_condition', Condition()), \
             patch('tatai.remote.broker_publisher.time.monotonic', side_effect=lambda: clock[0]), \
             patch.object(publisher, 'flush_once', side_effect=batch), \
             patch.object(publisher, '_drain_pulls', side_effect=pull):
            publisher._last_flush_at = None
            publisher._dirty_since = None
            publisher.board_changed({SID})
            publisher._run()
        return times, pulls

    def test_run_idle_first_change_and_continuous_five_second_cadence(self):
        self.assertEqual((self.publisher.debounce, self.publisher.min_interval,
                          self.publisher.max_hot_sessions), (0.5, 5.0, 8))
        self.demand('board:summary')
        self.publisher.flush_once()
        def flushed(count, now):
            if count == 3:
                self.publisher._stopping = True
            else:
                self.publisher.board_changed({SID})
        times, pulls = self.run_with_clock(flushed)
        self.assertEqual(times, [100.5, 105.5, 110.5])
        self.assertEqual(pulls, [])

    def test_run_cold_pull_is_immediate_and_does_not_flush_or_reset_cadence(self):
        self.demand('board:summary')
        self.publisher.flush_once()
        tid = bc.topic_id_for(self.channel.key.channel_key, 'session:' + SID + ':messages')
        def flushed(count, now):
            if count == 2:
                self.publisher._stopping = True
            else:
                self.publisher.board_changed({SID})
                self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
        def pulled(now):
            self.assertTrue(self.publisher._dirty)
            self.assertEqual(self.publisher._last_flush_at, 100.5)
        times, pulls = self.run_with_clock(flushed, pulled)
        self.assertEqual(times, [100.5, 105.5])
        self.assertEqual(pulls, [100.5])

    def test_run_new_demanded_topic_wakes_after_debounce_not_five_seconds(self):
        summary = self.demand('board:summary')
        self.publisher.flush_once()
        other = bc.topic_id_for(self.channel.key.channel_key, 'session:' + SID + ':messages')
        def flushed(count, now):
            if count == 2:
                self.publisher._stopping = True
            else:
                self.publisher.on_event(BrokerDemandChanged(self.channel.id, 5, [summary, other]))
                self.assertTrue(self.publisher._urgent_dirty)
        times, _ = self.run_with_clock(flushed)
        self.assertEqual(times, [100.5, 101.0])

    def test_hot_sessions_never_prewarm_unsubscribed_meta(self):
        self.demand('board:sessions')
        self.publisher.flush_once()
        self.assertFalse(any(name.endswith(':meta') for name in self.reads))

    def test_worker_change_republishes_demanded_root_meta_in_same_batch(self):
        worker_sid = '22222222-2222-4222-8222-222222222222'
        names = ['board:sessions', 'session:' + SID + ':meta']
        tids = [bc.topic_id_for(self.channel.key.channel_key, name) for name in names]
        self.publisher.on_event(BrokerDemandChanged(self.channel.id, 5, tids))
        self.publisher.flush_once()
        self.reads.clear()
        self.source.sent.clear()
        # Simulate a team worker raising ask_question: dirty_sids only carries worker_sid,
        # while board:sessions reflects the updated pending_questions on the team root SID.
        self.payloads['board:sessions'] = {
            'sessions': [
                {'session_id': SID, 'status': 'running', 'awaiting': 'question',
                 'pending_questions': [{'id': 'q-1'}]},
                {'session_id': SID2, 'status': 'completed'},
            ],
            'sessions_rev': 'r-q1',
        }
        self.payloads['session:' + SID + ':meta'] = {
            'session_id': SID, 'questions': {'connected': True, 'pending': [{'id': 'q-1'}]},
        }
        self.publisher.board_changed(43, changed_sids=[worker_sid])
        self.publisher.flush_once()
        self.assertEqual(self.reads['board:sessions'], 1)
        self.assertEqual(self.reads['session:' + SID + ':meta'], 1)
        meta_tid = bc.topic_id_for(self.channel.key.channel_key, 'session:' + SID + ':meta')
        self.assertTrue(any(item[1] == meta_tid for item in self.source.sent))

    def test_real_large_inprocess_json_compresses_and_publishes(self):
        from tatai.web import handler
        from tatai.web.inprocess import dispatch_inprocess
        name = 'session:' + SID + ':messages'
        self.board.token, self.board.connector_token = 'board-token', 'token'
        self.board.auth = SimpleNamespace(enforce=True)
        self.board.server_port = 38573
        payload = {'messages': [{'text': 'x' * (5 * 1024 * 1024)}]}
        def route(h, path, match):
            h.send_json(200, payload)
        self.publisher._reader = None
        self.demand(name)
        with patch.object(handler, 'GET_ROUTES', [(lambda path: path.endswith('/messages'), route)]), \
             patch('tatai.web.inprocess.dispatch_inprocess', wraps=dispatch_inprocess) as dispatch:
            self.publisher.flush_once()
        self.assertEqual(dispatch.call_args.kwargs['max_response_bytes'], 32 * 1024 * 1024)
        self.assertEqual(len(self.source.sent), 1)
        self.assertLess(len(self.source.sent[0][-1]), 200 * 1024)
        self.assertEqual(self.decode(self.source.sent[0]), payload)
        self.assertEqual(self.publisher.metrics()['pull_errors'], 0)

    def test_oversize_failure_remembered_until_stamp_changes_and_pull_returns_not_found(self):
        from tatai.web.inprocess import ResponseTooLarge
        name = 'session:' + SID + ':messages'
        for error in (ResponseTooLarge(), bc.BrokerBlobTooLarge('broker ciphertext too large')):
            with self.subTest(error=type(error).__name__):
                tid = self.demand(name)
                topic = self.publisher._index[self.channel.id, tid][1]
                self.publisher._drop_baseline(self.channel, topic)
                with patch.object(self.publisher, '_read', side_effect=error) as read, \
                     patch('tatai.remote.broker_publisher.LOG.warning') as warning, \
                     patch('tatai.remote.broker_publisher.LOG.exception') as exception:
                    self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                    self.publisher.flush_once()
                    for _ in range(4):
                        self.publisher.board_changed(1, [SID])
                        self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                        self.publisher.flush_once()
                    self.assertEqual(read.call_count, 1)
                    self.assertEqual(warning.call_count, 1)
                    exception.assert_not_called()
                    self.assertEqual(self.source.errors[-1], (self.channel.id, tid, BrokerStatus.NOT_FOUND))
                    self.stamps[name] += 1
                    self.publisher.board_changed(2, [SID])
                    self.publisher.flush_once()
                    self.assertEqual(read.call_count, 2)

    def test_oversized_messages_without_stamp_recover_on_cold_pull(self):
        from tatai.web.inprocess import ResponseTooLarge
        name = 'session:' + SID + ':messages'
        self.publisher._stamp_reader = lambda *args: None
        payload = {'messages': [{'role': 'user', 'text': 'within budget'}]}
        for error in (ResponseTooLarge(), bc.BrokerBlobTooLarge('broker ciphertext too large')):
            with self.subTest(error=type(error).__name__):
                tid = self.demand(name)
                topic = self.publisher._index[self.channel.id, tid][1]
                self.publisher._drop_baseline(self.channel, topic)
                sent, errors = len(self.source.sent), len(self.source.errors)
                with patch.object(self.publisher, '_read', side_effect=[error, payload]) as read:
                    self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                    self.publisher.flush_once()
                    self.assertEqual(read.call_count, 1)
                    self.assertTrue(topic.oversized)
                    self.assertIsNone(topic.stamp)
                    self.assertEqual(len(self.source.sent), sent)
                    self.assertEqual(self.source.errors[-1],
                                     (self.channel.id, tid, BrokerStatus.NOT_FOUND))
                    self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                    self.publisher.flush_once()
                    self.assertEqual(read.call_count, 2)
                    self.assertFalse(topic.oversized)
                    self.assertIsNone(topic.stamp)
                    self.assertEqual(len(self.source.errors), errors + 1)
                    self.assertEqual(len(self.source.sent), sent + 1)
                    self.assertEqual(self.source.sent[-1][4], K.SNAPSHOT)
                    self.assertEqual(self.decode(self.source.sent[-1]), payload)

    def test_oversized_topics_ignore_unrelated_changes_in_jobs_and_warm(self):
        for leaf in ('messages', 'meta'):
            with self.subTest(leaf=leaf):
                name = 'session:' + SID + ':' + leaf
                tid = self.demand(name)
                topic = self.publisher._index[self.channel.id, tid][1]
                self.publisher._drop_baseline(self.channel, topic)
                if leaf == 'messages':
                    self.channel.hot.add(tid)
                self.publisher.board_changed(1, [SID])
                original_read = self.publisher._read
                def read(channel, current):
                    if current.name == name:
                        raise bc.BrokerBlobTooLarge('too large')
                    return original_read(channel, current)
                with patch.object(self.publisher, '_read', side_effect=read) as reader, \
                     patch.object(self.publisher, '_stamp', wraps=self.publisher._stamp) as stamp, \
                     patch('tatai.remote.broker_publisher.LOG.warning') as warning:
                    self.publisher.flush_once()
                    self.assertTrue(topic.oversized)
                    reads, stamps, warnings = reader.call_count, stamp.call_count, warning.call_count
                    for seq in range(2, 6):
                        self.publisher.board_changed(seq, [SID2])
                        self.publisher.flush_once()
                    self.assertEqual((reader.call_count, stamp.call_count, warning.call_count), (reads, stamps, warnings))
                    self.stamps[name] += 1
                    self.publisher.board_changed(6, [SID])
                    self.publisher.flush_once()
                    self.assertEqual(reader.call_count, reads + 1)
                    self.assertEqual(warning.call_count, warnings + 1)
                    # A repeated pull still evaluates its fingerprint and replies cleanly without rereading it.
                    self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                    self.publisher.flush_once()
                    self.assertEqual(self.source.errors[-1][-1], BrokerStatus.NOT_FOUND)
                    self.assertGreater(stamp.call_count, stamps)
                    self.stamps[name] += 1
                    self.publisher.board_changed(7, [SID])
                    self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                    self.publisher.flush_once()
                    self.assertEqual(reader.call_count, reads + 2)

    def test_oversized_unread_hot_topic_skips_unrelated_changes_and_recovers(self):
        name = 'session:' + SID2 + ':messages'
        self.demand('board:sessions')
        original_read = self.publisher._read
        def oversized_read(channel, topic):
            if topic.name == name:
                raise bc.BrokerBlobTooLarge('too large')
            return original_read(channel, topic)
        with patch.object(self.publisher, '_read', side_effect=oversized_read), \
             patch('tatai.remote.broker_publisher.LOG.warning'):
            self.publisher.flush_once()
        tid = bc.topic_id_for(self.channel.key.channel_key, name)
        topic = self.channel.topics[tid]
        self.assertIn(tid, self.channel.hot)
        self.assertTrue(topic.oversized)
        self.assertIsNone(topic.payload_hash)
        self.reads.clear()
        with patch.object(self.publisher, '_stamp_reader', wraps=self.publisher._stamp_reader) as stamps:
            for seq in range(1, 4):
                self.payloads['board:sessions']['sessions'][0]['content_stamp'] = str(seq)
                self.payloads['board:sessions']['sessions_rev'] = str(seq + 1)
                self.publisher.board_changed(seq, [SID])
                self.publisher.flush_once()
            self.assertEqual(self.reads[name], 0)
            self.assertEqual(sum(call.args[0] == name for call in stamps.call_args_list), 0)
            self.stamps[name] += 1
            self.payloads[name] = {'messages': [{'role': 'assistant', 'text': 'final reply'}]}
            self.publisher.board_changed(4, [SID2])
            self.publisher.flush_once()
            self.assertEqual(self.reads[name], 1)
            self.assertEqual(sum(call.args[0] == name for call in stamps.call_args_list), 1)
        self.assertFalse(topic.oversized)
        self.assertIsNotNone(topic.payload_hash)
        latest = next(item for item in reversed(self.source.sent) if item[1] == tid)
        self.assertEqual(self.decode(latest), self.payloads[name])

    def test_compressed_ciphertext_budget_is_still_four_mib(self):
        from tatai.remote.constants import MAX_BROKER_OBJECT_BYTES
        with self.assertRaises(bc.BrokerBlobTooLarge):
            bc.seal_broker_blob(b'k' * 32, A, self.channel.id, b't' * 16, 1, 1,
                                K.SNAPSHOT, os.urandom(MAX_BROKER_OBJECT_BYTES + 1024))

    def test_pull_wakes_worker_without_debounce(self):
        self.publisher.flush_once()
        self.publisher.debounce = 30
        self.publisher.start()
        try:
            sent = threading.Event()
            original = self.source.send_broker_pub
            def publish(*args):
                result = original(*args)
                sent.set()
                return result
            self.source.send_broker_pub = publish
            tid = bc.topic_id_for(self.channel.key.channel_key, 'board:summary')
            self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
            self.assertTrue(sent.wait(1))
        finally:
            self.publisher.stop()

    def test_board_list_true_delta_and_full_checkpoint(self):
        self.demand('board:sessions')
        self.publisher.flush_once()
        self.source.sent.clear()
        payload = self.payloads['board:sessions']
        payload['sessions_rev'] = '2'
        payload['sessions'][0]['title'] = 'new'
        self.publisher.board_changed()
        self.publisher.flush_once()
        published = next(m for m in self.source.sent if m[1] == bc.topic_id_for(self.channel.key.channel_key, 'board:sessions'))
        self.assertEqual(published[4], K.DELTA)
        data = self.decode(published)
        self.assertEqual(data['base_rev'], '1')
        self.assertEqual(data['rev'], '2')
        self.assertEqual(len(data['upserts']), 1)
        self.assertEqual(data['order'], [SID, SID2])
        topic = self.publisher._index[self.channel.id, published[1]][1]
        topic.deltas = 63
        payload['sessions_rev'] = '3'
        self.publisher.board_changed()
        self.publisher.flush_once()
        published = next(m for m in reversed(self.source.sent) if m[1] == topic.id)
        self.assertEqual(published[4], K.SNAPSHOT)

    def test_append_only_delta_and_content_stamp_suppresses_repeat_reads(self):
        name = 'session:' + SID + ':messages'
        self.payloads[name] = {'messages': [{'role': 'user', 'text': 'one'}], 'stamp': '1'}
        self.demand(name)
        self.publisher.flush_once()
        for _ in range(10):
            self.publisher.board_changed()
            self.publisher.flush_once()
        self.assertEqual(self.reads[name], 1)
        self.payloads[name]['messages'].append({'role': 'assistant', 'text': 'two'})
        self.payloads[name]['stamp'] = '2'
        self.stamps[name] += 1
        self.publisher.board_changed()
        self.publisher.flush_once()
        self.assertEqual(self.source.sent[-1][4], K.DELTA)
        data = self.decode(self.source.sent[-1])
        self.assertEqual(data['base_count'], 1)
        self.assertEqual(len(data['append']), 1)
        self.payloads[name]['messages'][0]['text'] = 'edit'
        self.stamps[name] += 1
        self.publisher.board_changed()
        self.publisher.flush_once()
        self.assertEqual(self.source.sent[-1][4], K.SNAPSHOT)

    def test_hot_prewarm_bounded_to_default_and_sleep_stops_work(self):
        rows = [{'session_id': '00000000-0000-0000-0000-%012d' % i, 'status': 'completed', 'unread': True} for i in range(25)]
        self.board.sessions = {row['session_id']: row for row in rows}
        self.payloads['board:sessions']['sessions'] = rows
        self.demand('board:sessions')
        self.publisher.flush_once()
        self.assertEqual(self.publisher.metrics()['hot_sessions'], 8)
        self.assertEqual(sum(n for topic, n in self.reads.items() if topic.endswith(':messages')), 8)
        self.demand('board:sessions', 0)
        reads = sum(self.reads.values())
        self.publisher.flush_once()
        self.assertEqual(sum(self.reads.values()), reads)

    def test_cold_pull_singleflight_forces_snapshot_and_rejects_unknown(self):
        name = 'session:' + SID + ':messages'
        tid = bc.topic_id_for(self.channel.key.channel_key, name)
        for _ in range(5):
            self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
        self.publisher.flush_once()
        self.assertEqual(self.reads[name], 1)
        self.assertEqual(self.source.sent[-1][4], K.SNAPSHOT)
        self.publisher.on_event(BrokerPullRequested(self.channel.id, b'?' * 16))
        self.publisher.flush_once()
        self.assertEqual(self.source.errors[-1][-1], BrokerStatus.FORBIDDEN)

    def test_share_isolation_rotation_and_broadcast_to_remaining_owners(self):
        scope = ShareScope(b's' * 16, SID, 'view', 'readonly', 'guest')
        self.source.shares[6] = scope
        self.publisher.on_event(ShareSessionOpened(6, scope, 3))
        share = self.publisher._channels[bc.share_channel_id(A, scope.share_id)]
        wrong = bc.topic_id_for(share.key.channel_key, 'session:' + SID2 + ':messages')
        self.publisher.on_event(BrokerPullRequested(share.id, wrong))
        self.publisher.flush_once()
        self.assertEqual(self.source.errors[-1], (share.id, wrong, 403))
        self.demand('share:messages', 1, share)
        self.publisher.flush_once()
        self.assertEqual(self.decode(self.source.sent[-1]), {'messages': []})
        old = self.channel.key
        self.source.owners.remove(1)
        before = len(self.source.channel_keys)
        self.publisher.rotate_owner()
        self.assertEqual(len(self.source.channel_keys) - before, 4)
        self.assertNotEqual(self.channel.key.channel_key, old.channel_key)
        self.assertEqual(share.key.key_epoch, 2)
        self.assertIn((self.channel.id,), self.source.purges)
        self.assertFalse(self.channel.demanded)
        self.publisher.rotate_share(scope.share_id_str)
        self.assertNotIn(share.id, self.publisher._channels)

    def test_old_protocol_not_granted_and_reconnect_advances_epoch(self):
        before = len(self.source.grants)
        self.publisher.on_event(SessionOpened(8, b'x' * 32, 2))
        self.assertEqual(len(self.source.grants), before)
        self.demand('board:summary')
        self.publisher.flush_once()
        old = self.channel.key.key_epoch
        # Ready can arrive after a new relay dial; the fake has no live sessions to replay.
        self.source.owners.clear()
        self.publisher.on_event(BrokerReady(True))
        self.assertGreater(self.channel.key.key_epoch, old)
        self.assertFalse(self.channel.demanded)
        self.assertTrue(self.publisher.metrics()['sleeping'])

    def test_rotation_during_read_discards_old_generation(self):
        self.demand('board:summary')
        old_read = self.publisher._reader
        def read(topic, scope):
            self.publisher.rotate_owner()
            return old_read(topic, scope)
        self.publisher._reader = read
        self.publisher.flush_once()
        self.assertFalse(self.source.sent)

    def test_last_unsubscribe_cancels_queued_cold_read(self):
        tid = self.demand('board:summary')
        self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
        self.demand('board:summary', 0)
        self.publisher.flush_once()
        self.assertFalse(self.source.sent)
        self.assertFalse(self.reads)
        self.assertEqual(self.publisher.metrics()['pending_pulls'], 0)

    def test_precise_event_indexes_new_session_and_removes_deleted_session(self):
        third = '0f8fad5b-d9cb-469f-a165-708677289510'
        self.board.sessions[third] = {'session_id': third}
        self.publisher.board_changed({third})
        self.publisher.flush_once()
        pair = (self.channel.id, bc.topic_id_for(self.channel.key.channel_key, 'session:' + third + ':messages'))
        self.assertIn(pair, self.publisher._index)
        del self.board.sessions[third]
        self.publisher.board_changed({third})
        self.publisher.flush_once()
        self.assertNotIn(pair, self.publisher._index)

    def test_failed_rotation_freezes_future_publishing(self):
        self.demand('board:summary')
        self.publisher.flush_once()
        before = len(self.source.sent)
        with patch.object(self.publisher.keys, 'rotate', side_effect=StorageError('failed', self.temp.name)):
            with self.assertRaises(StorageError):
                self.publisher.rotate_owner()
        self.payloads['board:summary']['count'] = 3
        self.publisher.board_changed()
        self.publisher.flush_once()
        self.assertEqual(len(self.source.sent), before)
        self.assertFalse(self.publisher.metrics()['ready'])

    def test_identity_reset_fences_old_pending_work(self):
        self.demand('board:summary')
        self.publisher.flush_once()
        new_source = Source()
        new_source.agent_id = b'n' * 32
        self.publisher.replace_connector(new_source)
        self.assertFalse(self.publisher._index)
        self.assertFalse(self.publisher._ready)
        self.assertEqual(self.publisher.metrics()['baseline_bytes'], 0)
        new_source.owners.clear()
        self.publisher.on_event(BrokerReady(True))
        new_source.owners.add(1)
        self.publisher.on_event(SessionOpened(1, b'd' * 32, 3))
        self.assertIn(bc.owner_channel_id(new_source.agent_id), self.publisher._channels)
        self.assertNotIn(self.channel.id, self.publisher._channels)

    def test_online_idle_worker_does_not_scan_or_publish_for_seven_tenths(self):
        name = 'session:' + SID + ':messages'
        self.demand(name)
        self.publisher.flush_once()
        reads, sent = sum(self.reads.values()), len(self.source.sent)
        with patch.object(self.publisher, 'flush_once', wraps=self.publisher.flush_once) as flush:
            with patch.object(self.publisher, '_stamp', wraps=self.publisher._stamp) as stamp:
                self.publisher.start()
                try:
                    # Wait longer than two former 250ms polling intervals, with a real live subscriber.
                    self.assertFalse(threading.Event().wait(0.7))
                    self.assertEqual(flush.call_count, 0)
                    self.assertEqual(stamp.call_count, 0)
                    self.assertEqual(sum(self.reads.values()), reads)
                    self.assertEqual(len(self.source.sent), sent)
                    woke = threading.Event()
                    original = self.publisher.flush_once
                    def run():
                        original()
                        woke.set()
                    self.publisher.flush_once = run
                    self.publisher.board_changed({SID})
                    self.assertTrue(woke.wait(2))
                finally:
                    self.publisher.stop()

    def test_lru_eviction_preserves_fingerprints_without_snapshot_ping_pong(self):
        names = ['session:' + ('00000000-0000-0000-0000-%012d' % i) + ':messages' for i in range(6)]
        for name in names:
            sid = name.split(':')[1]
            self.board.sessions[sid] = {'session_id': sid}
            self.payloads[name] = {'messages': [{'text': 'x' * (3 * 1024 * 1024)}]}
        self.publisher.board_changed()
        self.publisher._refresh_index()
        tids = [bc.topic_id_for(self.channel.key.channel_key, name) for name in names]
        self.publisher.on_event(BrokerDemandChanged(self.channel.id, 5, tids))
        self.publisher.flush_once()
        topics = [self.publisher._index[self.channel.id, tid][1] for tid in tids]
        self.assertTrue(any(topic.snapshot is None for topic in topics))
        self.assertTrue(all(topic.stamp == 0 and len(topic.payload_hash) == 32 for topic in topics))
        self.assertLessEqual(self.publisher.metrics()['baseline_bytes'], 16 * 1024 * 1024)
        reads, sent = sum(self.reads.values()), len(self.source.sent)
        for _ in range(3):
            self.publisher.board_changed()
            self.publisher.flush_once()
        self.assertEqual(sum(self.reads.values()), reads)
        self.assertEqual(len(self.source.sent), sent)
        # Even without a usable stamp, identical payload hashes prohibit encryption/republication.
        self.publisher._stamp_reader = lambda *args: None
        with patch('tatai.remote.broker_publisher.bc.seal_broker_blob', side_effect=AssertionError('unchanged encrypted')):
            self.publisher.board_changed()
            self.publisher.flush_once()
        self.assertEqual(len(self.source.sent), sent)
        pair = (self.channel.id, tids[0])
        self.publisher.on_event(BrokerPullRequested(*pair))
        self.publisher.flush_once()  # Force recovery still returns a complete snapshot despite matching hash.
        self.assertEqual(len(self.source.sent), sent + 1)
        self.assertEqual(self.source.sent[-1][4], K.SNAPSHOT)
        self.publisher._drop_baseline(self.channel, topics[0])
        self.assertIsNone(topics[0].payload_hash)
        self.assertIsNone(topics[0].stamp)

    def test_sliding_tail_delta_and_snapshot_fallbacks(self):
        for name in ('session:' + SID + ':messages', 'share:messages'):
            with self.subTest(name=name):
                topic = SimpleNamespace(name=name, deltas=0, snapshot={'messages': [1, 2, 3], 'window_start': 7})
                kind, doc = BrokerPublisher._delta(topic, {'messages': [2, 3, 4], 'window_start': 8})
                self.assertEqual(kind, K.DELTA)
                self.assertEqual((doc['base_count'], doc['base_window_start'], doc['trim_head'], doc['append']),
                                 (3, 7, 1, [4]))
                kind, doc = BrokerPublisher._delta(topic, {'messages': [1, 2, 3, 4], 'window_start': 7})
                self.assertEqual(kind, K.DELTA)
                self.assertEqual(doc['base_window_start'], 7)
                self.assertNotIn('trim_head', doc)
                kind, doc = BrokerPublisher._delta(topic, {'messages': [4], 'window_start': 10})
                self.assertEqual((kind, doc['trim_head'], doc['append']), (K.DELTA, 3, [4]))
                for payload in ({'messages': [9, 3, 4], 'window_start': 8},
                                {'messages': [4], 'window_start': 11},
                                {'messages': [1, 2, 3], 'window_start': 6}):
                    self.assertEqual(BrokerPublisher._delta(topic, payload)[0], K.SNAPSHOT)

    def test_pull_preempts_dirty_and_new_pulls_preempt_between_background_jobs(self):
        names = ['board:summary', 'board:approvals', 'board:sessions']
        self.publisher.on_event(BrokerDemandChanged(self.channel.id, 5, [
            bc.topic_id_for(self.channel.key.channel_key, n) for n in names]))
        foreground = 'session:' + SID + ':messages'
        followup = 'session:' + SID2 + ':messages'
        tid = bc.topic_id_for(self.channel.key.channel_key, foreground)
        self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
        order = []
        def read(name, scope):
            order.append(name)
            if name.startswith('board:') and followup not in order:
                self.publisher.on_event(BrokerPullRequested(self.channel.id,
                    bc.topic_id_for(self.channel.key.channel_key, followup)))
            return self.read(name, scope)
        with patch.object(self.publisher, '_reader', side_effect=read):
            self.publisher.flush_once()
        self.assertEqual(order[0], foreground)
        first_background = next(i for i, n in enumerate(order) if n.startswith('board:'))
        self.assertEqual(order[first_background + 1], followup)
        self.assertFalse(self.publisher._pulls)

    def test_pull_preempts_newly_discovered_warm_jobs(self):
        self.demand('board:sessions')
        order = []
        def read(name, scope):
            order.append(name)
            if name.endswith(':messages') and 'board:summary' not in order:
                self.publisher.on_event(BrokerPullRequested(self.channel.id,
                    bc.topic_id_for(self.channel.key.channel_key, 'board:summary')))
            return self.read(name, scope)
        with patch.object(self.publisher, '_reader', side_effect=read):
            self.publisher.flush_once()
        self.assertEqual(order[0], 'board:sessions')
        first_warm = next(i for i, name in enumerate(order) if name.endswith(':messages'))
        self.assertEqual(order[first_warm + 1], 'board:summary')
        self.assertEqual(sum(name.endswith(':messages') for name in order), 1)

    def test_completed_unread_hot_quota_respects_explicit_limit(self):
        for limit in (0, 8, 16, 32):
            with self.subTest(limit=limit):
                self.publisher.max_hot_sessions = limit
                rows = [{'session_id': '00000000-0000-0000-0000-%012d' % i,
                         'status': 'running' if i < 40 else 'completed', 'unread': i >= 40,
                         'needs_input': i < 40, 'last_activity_at': i} for i in range(60)]
                self.payloads['board:sessions'] = {'sessions': rows, 'sessions_rev': str(limit)}
                self.demand('board:sessions')
                self.publisher.board_changed()
                self.publisher.flush_once()
                chosen = [self.channel.topics[tid].name.split(':')[1] for tid in self.channel.hot]
                self.assertEqual(len(chosen), limit)
                if limit:
                    self.assertIn(rows[39]['session_id'], chosen)
                    self.assertTrue(all(int(sid[-12:]) < 40 for sid in chosen))
        self.assertEqual(BrokerPublisher(self.source, self.board, self.temp.name, 'token',
                                        max_hot_sessions=8).max_hot_sessions, 8)
        self.assertEqual(BrokerPublisher(self.source, self.board, self.temp.name, 'token',
                                        max_hot_sessions=100).max_hot_sessions, 32)

    def test_hot_only_prewarms_active_or_unread_sessions(self):
        states = [dict(status=status) for status in ('running', 'starting', 'launching')]
        states += [dict(status='idle', **{flag: True})
                   for flag in ('needs_input', 'needs_approval', 'awaiting', 'unread')]
        states += [dict(status='completed', unread=True), dict(status='idle'),
                   dict(status='completed', unread=False), dict(status='failed')]
        rows = [dict(state, session_id='00000000-0000-0000-0000-%012d' % i)
                for i, state in enumerate(states)]
        self.payloads['board:sessions'] = {'sessions': rows, 'sessions_rev': 'hot'}
        self.demand('board:sessions')
        self.publisher.flush_once()
        chosen = {self.channel.topics[tid].name for tid in self.channel.hot}
        self.assertEqual(chosen, {'session:' + row['session_id'] + ':messages' for row in rows[3:8]})
        self.assertFalse(any(self.reads['session:' + row['session_id'] + ':messages'] for row in rows[:3] + rows[8:]))

    def test_integrator_index_and_cold_disk_and_ledger_resolution(self):
        sid3 = '00000000-0000-0000-0000-000000000003'
        view = {'session_id': sid3, 'is_repo_integrator': True}
        with patch.object(self.publisher, '_integrator_views', return_value=[view]):
            self.publisher._refresh_index(True, set())
            tid = bc.topic_id_for(self.channel.key.channel_key, 'session:' + sid3 + ':messages')
            self.assertIn((self.channel.id, tid), self.publisher._index)
        self.board.observed_sessions_path = Path(self.temp.name) / 'observed.json'
        for source in ('disk', 'integrator', 'ledger'):
            with self.subTest(source=source), \
                 patch('observed_sessions.read', return_value={sid3: view} if source == 'disk' else {}), \
                 patch.object(self.publisher, '_integrator_views', return_value=[view] if source == 'integrator' else []), \
                 patch.object(self.publisher, '_resolve_task', return_value=None if source == 'ledger' else view), \
                 patch('tatai.core.teams.all_ledger_stamps', return_value={sid3: 't1'} if source == 'ledger' else {}), \
                 patch('tatai.core.teams.has_team_history', return_value=source == 'ledger'):
                self.publisher._index.pop((self.channel.id, tid), None)
                self.channel.topics.pop(tid, None)
                self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                self.publisher.flush_once()
                self.assertEqual(self.source.sent[-1][1], tid)
                self.assertIn((self.channel.id, tid), self.publisher._index)
                self.publisher.on_event(BrokerPullRequested(self.channel.id, b'?' * 16))
                self.publisher.flush_once()
                self.assertEqual(self.source.errors[-1][-1], BrokerStatus.FORBIDDEN)

    def test_stamp_resolves_restored_integrator_and_ledger_history(self):
        topic = self.channel.topics[bc.topic_id_for(self.channel.key.channel_key, 'session:' + SID + ':messages')]
        self.publisher._stamp_reader = None
        for task in ({'session_id': SID}, {'session_id': SID, 'is_repo_integrator': True}, None):
            with self.subTest(task=task), patch.object(self.publisher, '_resolve_task', return_value=task), \
                 patch('tatai.core.events.content_stamp', return_value='content') as content, \
                 patch('tatai.core.teams.ledger_stamp', return_value='ledger'):
                self.assertEqual(self.publisher._stamp(self.channel, topic), 'content' if task else 'ledger')
                self.assertEqual(content.call_count, int(task is not None))

    def test_poison_read_backoff_and_stamp_change_recovery(self):
        name = 'session:' + SID + ':messages'
        tid = self.demand(name)
        topic = self.channel.topics[tid]
        clock = [100.0]
        with patch('tatai.remote.broker_publisher.time.monotonic', side_effect=lambda: clock[0]), \
             patch.object(self.publisher, '_read', side_effect=ValueError('poison')) as read, \
             patch('tatai.remote.broker_publisher.LOG.warning'):
            self.publisher.flush_once()
            self.assertEqual((topic.error_count, topic.error_until), (1, 102))
            for i in range(5):
                self.publisher.board_changed()
                self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                self.publisher.flush_once()
            self.assertEqual(read.call_count, 1)
            self.assertEqual(self.source.errors[-1][-1], BrokerStatus.NOT_FOUND)
            clock[0] = 102
            self.publisher.board_changed()
            self.publisher.flush_once()
            self.assertEqual((read.call_count, topic.error_count, topic.error_until), (2, 2, 106))
            self.stamps[name] += 1
            self.publisher.board_changed()
            self.publisher.flush_once()
            self.assertEqual(read.call_count, 3)
        self.stamps[name] += 1
        self.publisher.board_changed()
        self.publisher.flush_once()
        self.assertEqual((topic.error_count, topic.error_until, topic.error_stamp), (0, 0, None))
        self.assertEqual(self.source.sent[-1][1], tid)

    def test_stamp_failure_without_version_is_backed_off(self):
        tid = self.demand('session:' + SID + ':messages')
        with patch.object(self.publisher, '_stamp', side_effect=ValueError('stamp failed')) as stamp, \
             patch('tatai.remote.broker_publisher.LOG.warning'):
            self.publisher.flush_once()
            for _ in range(4):
                self.publisher.board_changed()
                self.publisher.on_event(BrokerPullRequested(self.channel.id, tid))
                self.publisher.flush_once()
            self.assertEqual(stamp.call_count, 1)
            self.assertEqual(self.source.errors[-1][-1], BrokerStatus.NOT_FOUND)

    def test_negative_cache_reset_on_drop_ready_and_rotation(self):
        name = 'session:' + SID + ':messages'
        tid = self.demand(name)
        topic = self.channel.topics[tid]
        for event in ('drop', 'ready', 'rotate'):
            with self.subTest(event=event):
                topic.error_stamp, topic.error_until, topic.error_count = 'bad', 100, 3
                if event == 'drop':
                    self.publisher._drop_baseline(self.channel, topic)
                elif event == 'ready':
                    self.publisher.on_event(BrokerReady(False))
                else:
                    self.publisher.rotate_owner()
                self.assertEqual((topic.error_stamp, topic.error_until, topic.error_count), (None, 0, 0))

    def test_task_resolution_memory_restore_and_integrator_fallback(self):
        self.assertEqual(self.publisher._resolve_task(SID), {'session_id': SID})
        self.board.sessions.pop(SID)
        self.board.resolve_or_restore_session = lambda sid: {'session_id': sid, 'restored': True}
        self.assertTrue(self.publisher._resolve_task(SID)['restored'])
        self.board.resolve_or_restore_session = lambda sid: None
        with patch.object(self.publisher, '_integrator_views', return_value=[{'session_id': SID, 'is_repo_integrator': True}]):
            self.assertTrue(self.publisher._resolve_task(SID)['is_repo_integrator'])

    def test_poison_serialization_is_isolated_from_other_topics(self):
        self.payloads['board:summary'] = {'bad': object()}
        names = ['board:summary', 'board:approvals']
        self.publisher.on_event(BrokerDemandChanged(self.channel.id, 1, [
            bc.topic_id_for(self.channel.key.channel_key, n) for n in names]))
        with patch('tatai.remote.broker_publisher.LOG.warning'):
            self.publisher.flush_once()
        self.assertEqual(len(self.source.sent), 1)
        self.assertEqual(self.decode(self.source.sent[-1]), {'approvals': []})

    def test_unchanged_board_rev_and_content_skips_serialization(self):
        self.demand('board:sessions')
        self.publisher.flush_once()
        with patch('tatai.remote.broker_publisher.json.dumps', side_effect=AssertionError('serialized unchanged board')):
            self.publisher.board_changed()
            self.publisher.flush_once()

    def test_worker_and_listener_lifecycle(self):
        self.publisher.start()
        self.assertEqual(len(self.board.listeners), 1)
        self.publisher.stop()
        self.assertFalse(self.board.listeners)


class SourceProtocolTest(unittest.TestCase):
    def setUp(self):
        identity = Identity.generate()
        self.agent = AgentConnector(identity, MemoryDeviceRegistry(), 'localhost', 'Mac')
        self.agent.link_state = 'ready'
    def test_cap_demand_pull_and_redial_fallback(self):
        events = self.agent.receive(envelope.encode_broker_cap(1, 4194304, 16777216), 0)
        self.assertIsInstance(events[0], BrokerReady)
        events = self.agent.receive(envelope.encode_broker_demand(b'c' * 16, 5, (b't' * 16,)), 0)
        self.assertEqual(events[0].subscriber_count, 5)
        self.assertIsInstance(self.agent.receive(envelope.encode_broker_pull(b'c' * 16, b't' * 16), 0)[0], BrokerPullRequested)
        self.agent.link_closed()
        self.assertFalse(self.agent.broker_enabled)
        self.assertFalse(self.agent.send_broker_pub(b'c' * 16, b't' * 16, 1, 1, 1, b'x'))
    def test_channel_key_default_and_publication_auto_chunks(self):
        self.agent.broker_enabled = True
        keys = TrafficKeys(DirectionKeys(b'k' * 32, bytes(12)), DirectionKeys(b'k' * 32, bytes(12)))
        agent = SecureSession('agent', keys, 3, 0)
        peer = SecureSession('device', keys, 3, 0)
        agent.accept('Mac', 0)
        peer.receive(agent.data_to_send()[0], 0)
        self.agent._conns[1] = SimpleNamespace(id=1, session=agent, device_id=b'd' * 32, share_scope=None)
        self.assertTrue(self.agent.grant_broker_channel(1, b'c' * 16))
        self.assertTrue(self.agent.send_channel_key(1, 1, b'c' * 16, 1, b'k' * 32))
        frame = peer.receive(agent.data_to_send()[0], 0)[0]
        self.assertIsInstance(frame, ChannelKeyReceived)
        self.assertEqual(frame.flags, 1)
        self.agent.send_broker_pub(b'c' * 16, b't' * 16, 1, 1, 1, b'x' * 40000)
        pubs = [envelope.parse_envelope(raw) for raw in self.agent._out]
        self.assertEqual([p.chunk_idx for p in pubs if p.type == E.BROKER_PUB], [0, 1, 2])
    def test_legacy_source_ignores_broker_application_calls(self):
        self.assertFalse(self.agent.grant_broker_channel(1, b'c' * 16))
        self.assertFalse(self.agent.send_channel_key(1, 1, b'c' * 16, 1, b'k' * 32))


class BoardNotificationTest(unittest.TestCase):
    def test_slow_listener_does_not_block_mutation_and_can_unregister(self):
        from tatai.core.board import Board as RealBoard
        board = RealBoard.__new__(RealBoard)
        board.events = threading.Condition()
        board.event_seq = 0
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        def cb(sids):
            entered.set()
            release.wait(2)
            done.set()
        board.register_event_listener(cb)
        try:
            board.bump_event_seq(changed_sids={SID}, wake_watcher=False)
            self.assertTrue(entered.wait(2))
            board.bump_event_seq(changed_sids={SID2}, wake_watcher=False)
            self.assertEqual(board.event_seq, 2)
            self.assertFalse(done.is_set())
        finally:
            board.unregister_event_listener(cb)
            release.set()
            board._event_listener_thread.join(2)


class TopicReadContractTest(unittest.TestCase):
    def test_real_inprocess_auth_and_routing_not_mocked_dispatch(self):
        from tatai.web.routes import broker_topic_snapshot
        from tatai.web.handler import GET_ROUTES
        from tatai.web import handler
        board = Board()
        board.token = 'test-board-token'
        board.connector_token = 'test-connector-token'
        board.auth = SimpleNamespace(enforce=True)
        board.server_port = 38573
        scope = ShareScope(b's' * 16, SID, 'view', 'readonly', 'guest')
        board.share_store = lambda: SimpleNamespace(get_active_by_id_str=lambda _: scope)
        def send(h, path, match):
            p = h.current_principal()
            h.send_json(200, {'messages': [], 'session': {'session_id': SID},
                             'kind': p.kind, 'scope': p.share_session_id})
        routes = [(lambda path: path == '/api/summary', send),
                  (lambda path: path == '/api/share/session', send),
                  (lambda path: path == '/api/sessions/' + SID + '/messages', send)]
        with patch.object(handler, 'GET_ROUTES', routes):
            own = broker_topic_snapshot(board, 'board:summary', board.connector_token, device_id=b'd' * 32)
            shared = broker_topic_snapshot(board, 'share:messages', board.connector_token, share_scope=scope)
            self.assertEqual(own['kind'], 'remote_device')
            self.assertEqual(shared['kind'], 'share_guest')
            self.assertEqual(shared['scope'], SID)
            with self.assertRaises(LookupError):
                broker_topic_snapshot(board, 'board:summary', 'wrong-token', device_id=b'd' * 32)

    def test_meta_preserves_real_followup_route_wrapper_for_idle_and_inflight(self):
        from tatai.web.routes import broker_topic_snapshot, get_followup
        from tatai.web.inprocess import dispatch_inprocess
        from tatai.web import handler
        board = Board()
        board.token, board.connector_token = 'test-board-token', 'test-connector-token'
        board.auth = SimpleNamespace(enforce=True)
        board.server_port = 38573
        def other(h, path, match):
            h.send_json(200, {'enabled': False})
        import re
        base = '/api/sessions/' + SID
        routes = [(lambda path: re.fullmatch('/api/sessions/([^/]+)/followup', path), get_followup),
                  (lambda path: path in {base + '/questions', base + '/confirmation', base + '/team'}, other)]
        queued = [{'text': 'queued'}]
        outbox = [{'id': 'pending'}]
        for public in (None, {'status': 'running', 'queued_messages': queued}):
            with self.subTest(public=public), patch.object(handler, 'GET_ROUTES', routes), \
                 patch.object(handler.Handler, '_session_followup_payload', return_value=(public, outbox, True)), \
                 patch.object(handler.Handler, '_public_queued_messages', return_value=queued):
                data = broker_topic_snapshot(board, 'session:' + SID + ':meta', board.connector_token,
                                             device_id=b'd' * 32)
                expected = {'followup': public, 'queued_messages': queued, 'outbox': outbox}
                self.assertEqual(data['followup'], expected)
                response = dispatch_inprocess(board, 'GET', base + '/followup',
                    [('Host', '127.0.0.1'), ('X-Tatai-Principal', 'remote-device'),
                     ('X-Tatai-Device-Id', __import__('tatai.remote.wire', fromlist=['b64url_encode']).b64url_encode(b'd' * 32)),
                     ('X-Tatai-Connector-Token', board.connector_token)], b'')
                self.assertEqual(response.status, 200)
                self.assertEqual(data['followup'], json.loads(response.body))

    def test_topic_routes_use_correct_principal_and_exact_payload(self):
        from tatai.web.routes import broker_topic_snapshot
        from tatai.web.inprocess import InProcessResponse
        from http.client import HTTPMessage
        board, calls = Board(), []
        def dispatch(server, method, target, headers, body, **kw):
            calls.append((target, dict(headers)))
            result = {'sessions': [{'session_id': SID}], 'sessions_rev': '1'} if target.startswith('/api/sessions?') else {'messages': [], 'followup': {}}
            return InProcessResponse(200, HTTPMessage(), json.dumps(result).encode())
        with patch('tatai.web.inprocess.dispatch_inprocess', side_effect=dispatch):
            result = broker_topic_snapshot(board, 'board:sessions', 'token', device_id=b'd' * 32)
            self.assertEqual(result['rev'], result['sessions_rev'])
            self.assertEqual(result['board_seq'], 0)
            broker_topic_snapshot(board, 'session:' + SID + ':messages', 'token', device_id=b'd' * 32)
            self.assertTrue(calls[-1][0].endswith('?tail=40&pv=3'))
            scope = ShareScope(b's' * 16, SID, 'view', 'readonly', 'guest')
            broker_topic_snapshot(board, 'share:messages', 'token', share_scope=scope)
            self.assertTrue(calls[-1][0].endswith('?tail=40&pv=3'))
            broker_topic_snapshot(board, 'share:meta', 'token', share_scope=scope)
            for target, headers in calls[2:]:
                self.assertEqual(headers['X-Tatai-Principal'], 'share-guest')
                self.assertNotIn('X-Tatai-Device-Id', headers)
                self.assertNotIn(SID2, target)
            before = len(calls)
            with self.assertRaises(PermissionError):
                broker_topic_snapshot(board, 'board:sessions', 'token', share_scope=scope)
            self.assertEqual(len(calls), before)



class EndToEndSourceTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_real_source_socket_five_authenticated_consumers_and_cached_replay(self):
        from websockets.asyncio.client import connect
        from tatai.remote.relay_server import RelayServer
        from tatai.remote.handshake import DeviceHandshake
        from tatai.remote.keys import SystemRandomness
        from tatai.remote.schedule import device_id_for
        relay = RelayServer(listen_port=0, relay_hosts=('localhost',))
        await relay.start()
        self.addAsyncCleanup(relay.stop)
        registry = MemoryDeviceRegistry()
        identity = Identity.generate()
        source = AgentConnector(identity, registry, 'localhost', 'Mac')
        devices = [Identity.generate() for _ in range(5)]
        for device in devices:
            registry.add(DeviceRecord(device_id_for(device.public_raw), device.public_raw, 'browser', 0))
        with tempfile.TemporaryDirectory() as home:
            board, reads = Board(), Counter()
            def read(topic, scope):
                reads[topic] += 1
                return {'count': 2}
            publisher = BrokerPublisher(source, board, home, 'token', reader=read)
            base = 'ws://127.0.0.1:%d/v1/' % relay.bound_port
            async with connect(base + 'agent', additional_headers={'X-Tower-Broker': '1'}) as wire:
                source.link_opened()
                source.receive(await wire.recv(), 0)
                for raw in source.data_to_send():
                    await wire.send(raw)
                source.receive(await wire.recv(), 0)
                for event in source.receive(await wire.recv(), 0):
                    publisher.on_event(event)
                async def source_recv():
                    events = source.receive(await asyncio.wait_for(wire.recv(), 3), 0)
                    for event in events:
                        publisher.on_event(event)
                    for raw in source.data_to_send():
                        await wire.send(raw)
                    return events
                async def barrier():
                    await wire.send(envelope.encode_ping(E.PING, bytes(8)))
                    while True:
                        raw = await asyncio.wait_for(wire.recv(), 3)
                        if envelope.parse_envelope(raw).type == E.PONG:
                            return
                        for event in source.receive(raw, 0):
                            publisher.on_event(event)
                        for outgoing in source.data_to_send():
                            await wire.send(outgoing)
                clients, grants = [], []
                try:
                    for device in devices:
                        client = await connect(base + 'client')
                        clients.append(client)
                        await client.send(envelope.encode_client_open(source.agent_id))
                        await source_recv()  # CONN_OPEN
                        opened = envelope.parse_envelope(await client.recv())
                        flow = DeviceHandshake(source.agent_id, identity.public_raw, device, SystemRandomness())
                        await client.send(envelope.encode_client_data(flow.start()))
                        await source_recv()
                        reply = envelope.parse_envelope(await client.recv())
                        await client.send(envelope.encode_client_data(flow.receive_reply(reply.payload)))
                        await source_recv()
                        session = SecureSession('device', flow.result.keys, flow.result.version, 0)
                        session.receive(envelope.parse_envelope(await client.recv()).payload, 0)
                        event = session.receive(envelope.parse_envelope(await client.recv()).payload, 0)[0]
                        self.assertIsInstance(event, ChannelKeyReceived)
                        grants.append(event)
                    await barrier()  # grants applied before subscribe
                    self.assertFalse(reads)
                    grant = grants[0]
                    tid = bc.topic_id_for(grant.channel_key, 'board:summary')
                    for client in clients:
                        await client.send(envelope.encode_client_broker_sub(grant.channel_id, tid))
                    # Each new subscriber count emits demand; only the first miss emits pull.
                    while publisher.metrics()['pending_pulls'] == 0:
                        await source_recv()
                    await barrier()  # drain all simultaneous demands without publishing per consumer
                    publisher.flush_once()
                    for raw in source.data_to_send():
                        await wire.send(raw)
                    data = []
                    for client in clients:
                        obj = envelope.parse_envelope(await asyncio.wait_for(client.recv(), 3))
                        sync = envelope.parse_envelope(await asyncio.wait_for(client.recv(), 3))
                        self.assertEqual((obj.type, sync.status), (E.CLIENT_BROKER_DATA, 200))
                        data.append(obj.payload)
                        self.assertEqual(json.loads(bc.open_broker_blob(grant.channel_key, source.agent_id,
                            obj.channel_id, obj.topic_id, obj.key_epoch, obj.seq, obj.kind, obj.payload)), {'count': 2})
                    self.assertEqual(len(set(data)), 1)
                    self.assertEqual((reads['board:summary'], publisher.metrics()['publications']), (1, 1))
                    # Repeated cloud reads never touch source data; seq cursor gives no-data up-to-date.
                    await clients[0].send(envelope.encode_client_broker_sub(grant.channel_id, tid, 1, 4))
                    sync = envelope.parse_envelope(await asyncio.wait_for(clients[0].recv(), 3))
                    self.assertEqual(sync.status, 0)
                    self.assertEqual(reads['board:summary'], 1)
                finally:
                    for client in clients:
                        await client.close()


if __name__ == '__main__':
    unittest.main()
