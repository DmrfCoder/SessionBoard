"""Disposable cross-runtime contracts and loopback Broker/PeerHub acceptance."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.remote import broker_crypto as bc, envelope, mux
from tatai.remote.constants import (BrokerGrantFlags as G, BrokerKind as K, BrokerScope,
                                    BrokerSubFlags as F, BrokerStatus, EnvelopeType as E)
from tatai.remote.keys import Identity
from tatai.remote.ids import agent_id_for
from tatai.remote.peer_hub import PeerError, _PeerWorker
from tatai.remote.relay_server import RelayServer
from tatai.remote.session import ChannelKeyReceived
from tatai.remote.wire import b64url_encode

ROOT = Path(__file__).resolve().parents[1]
A, C, T, KEY = b'a' * 32, b'c' * 16, b't' * 16, b'k' * 32


def worker(identity=None):
    source, device = identity or Identity.generate(), Identity.generate()
    w = _PeerWorker({'agent_id': b64url_encode(agent_id_for(source.public_raw)),
        'agent_public': b64url_encode(source.public_raw),
        'device_private_pkcs8': b64url_encode(device.to_pkcs8_pem())}, allow_insecure_loopback=True)
    w._loop = asyncio.get_running_loop()
    w._ws = AsyncMock()
    w._connected_event = asyncio.Event()
    return w


class CrossRuntimeTests(unittest.TestCase):
    def node(self, code, payload):
        result = subprocess.run(['node', '--input-type=module', '-e', code], cwd=ROOT,
            input=json.dumps(payload), text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_crypto_both_directions_raw_gzip_and_exact_ids_aad(self):
        code = r'''
import { webcrypto } from 'node:crypto';
if (!globalThis.crypto) globalThis.crypto = webcrypto;
import * as bc from './web/src/relay/broker_crypto.js';
let text=''; for await (const chunk of process.stdin) text+=chunk;
const input=JSON.parse(text), b=h=>new Uint8Array(Buffer.from(h,'hex')), hex=b=>Buffer.from(b).toString('hex');
const [key,a,c,t]=input.ids.map(b), out=[];
for (const item of input.items) {
 const body=await bc.openBrokerBlob(key,a,c,t,2n,4n,1,b(item.blob));
 const blob=await bc.sealBrokerBlob(key,a,c,t,2n,4n,1,b(item.body),{compress:item.compress});
 out.push({body:hex(body),blob:hex(blob)});
}
console.log(JSON.stringify({out,owner:hex(await bc.ownerChannelId(a)),share:hex(await bc.shareChannelId(a,t)),
 topic:hex(await bc.topicIdFor(key,'session:示例:messages')),aad:hex(bc.brokerAad(a,c,t,2n,4n,1))}));
'''
        body = ('多机跨语言密文' * 4000).encode()
        rows = [dict(body=body.hex(), compress=compress,
                blob=bc.seal_broker_blob(KEY, A, C, T, 2, 4, K.SNAPSHOT, body, compress=compress).hex())
                for compress in (False, True)]
        result = self.node(code, {'ids': [v.hex() for v in (KEY, A, C, T)], 'items': rows})
        self.assertEqual(result['owner'], bc.owner_channel_id(A).hex())
        self.assertEqual(result['share'], bc.share_channel_id(A, T).hex())
        self.assertEqual(result['topic'], bc.topic_id_for(KEY, 'session:示例:messages').hex())
        self.assertEqual(result['aad'], bc.broker_aad(A, C, T, 2, 4, 1).hex())
        for result in result['out']:
            self.assertEqual(bytes.fromhex(result['body']), body)
            self.assertEqual(bc.open_broker_blob(KEY,A,C,T,2,4,1,bytes.fromhex(result['blob'])), body)

    def test_large_compressed_json_cross_language_both_directions(self):
        body = json.dumps({'messages': [{'text': 'x' * (5 * 1024 * 1024)}]}, separators=(',', ':')).encode()
        blob = bc.seal_broker_blob(KEY, A, C, T, 2, 4, K.SNAPSHOT, body)
        code = r'''
import * as bc from './web/src/relay/broker_crypto.js';
let text=''; for await (const chunk of process.stdin) text+=chunk;
const input=JSON.parse(text), b=h=>new Uint8Array(Buffer.from(h,'hex'));
const [key,a,c,t]=input.ids.map(b);
const raw=await bc.openBrokerBlob(key,a,c,t,2n,4n,1,b(input.blob));
const doc=JSON.parse(new TextDecoder().decode(raw));
const blob=await bc.sealBrokerBlob(key,a,c,t,2n,4n,1,raw,{compress:true});
console.log(JSON.stringify({length:doc.messages[0].text.length,blob:Buffer.from(blob).toString('hex')}));
'''
        result = self.node(code, {'ids': [v.hex() for v in (KEY, A, C, T)], 'blob': blob.hex()})
        self.assertEqual(result['length'], 5 * 1024 * 1024)
        self.assertEqual(bc.open_broker_blob(KEY, A, C, T, 2, 4, K.SNAPSHOT, bytes.fromhex(result['blob'])), body)

    def test_all_envelopes_and_channel_key_exact_bytes_both_directions(self):
        rows = [envelope.encode_broker_cap(1, 4194304, 16777216),
            envelope.encode_broker_grant(7,C,G.READ),
            envelope.encode_broker_pub(C,T,4,2,K.DELTA,0,1,b'opaque'),
            envelope.encode_broker_purge(C), envelope.encode_broker_demand(C,2,(T,)),
            envelope.encode_broker_pull(C,T), envelope.encode_broker_pull_err(C,T,404),
            envelope.encode_client_broker_sub(C,T,3,F.SUBSCRIBE),
            envelope.encode_client_broker_data(C,T,4,2,K.SNAPSHOT,0,1,b'opaque'),
            envelope.encode_client_broker_sync(C,T,4,200),
            mux.encode_channel_key(BrokerScope.OWNER,C,2,KEY,G.READ,3)]
        code = r'''
import * as e from './web/src/relay/envelope.js';
import * as m from './web/src/relay/mux.js';
let text=''; for await(const chunk of process.stdin) text+=chunk;
const input=JSON.parse(text), b=h=>new Uint8Array(Buffer.from(h,'hex')), hex=b=>Buffer.from(b).toString('hex');
const c=b(input.c),t=b(input.t),key=b(input.key),p=new TextEncoder().encode('opaque');
const rows=[e.encodeBrokerCap(1,4194304,16777216),e.encodeBrokerGrant(7,c,1),e.encodeBrokerPub(c,t,4n,2n,2,0,1,p),
 e.encodeBrokerPurge(c),e.encodeBrokerDemand(c,2,[t]),e.encodeBrokerPull(c,t),e.encodeBrokerPullErr(c,t,404),
 e.encodeClientBrokerSub(c,t,3n,1),e.encodeClientBrokerData(c,t,4n,2n,1,0,1,p),e.encodeClientBrokerSync(c,t,4n,200),
 m.encodeChannelKey(1,c,2n,key,1,3)];
const parsed=input.rows.map((raw,i)=>i===10?m.parseFrame(b(raw),3):e.parseEnvelope(b(raw)));
console.log(JSON.stringify({rows:rows.map(hex),types:parsed.map(v=>v.type)}));
'''
        result = self.node(code, {'c': C.hex(), 't': T.hex(), 'key': KEY.hex(), 'rows': [r.hex() for r in rows]})
        self.assertEqual(result['rows'], [r.hex() for r in rows])
        types = [envelope.parse_envelope(bytes.fromhex(r)).type for r in result['rows'][:-1]]
        types.append(mux.parse_frame(bytes.fromhex(result['rows'][-1]),3).type)
        self.assertEqual(result['types'], types)

    def test_local_manager_background_hint_is_immutable_and_local_untouched(self):
        result = self.node(r"""
import {createLocalComputerManager} from './web/src/computers/local-manager.js';
const calls = [];
const fetch = async (path, init) => {
  calls.push({path, hint: new Headers(init?.headers).get('X-Tower-Broker-Watch')});
  return {ok:true, json: async () => ({peers:[{id:'one',state:'connected'}]})};
};
const local = {request: fetch};
const manager = createLocalComputerManager({directFetch:fetch,localTransport:local,net:{},doc:{}});
await manager.refreshPeers();
for (const headers of [{Accept:'application/json'}, [['Accept','application/json']], new Headers({Accept:'application/json'})]) {
  for (const marker of [{brokerWatch:false}, {background:true}, {priority:'low'}]) {
    const init = Object.freeze({...marker,headers});
    await manager.transportFor('one').request('/api/summary',init);
    if (new Headers(headers).has('X-Tower-Broker-Watch')) throw new Error('mutated headers');
  }
}
await manager.transportFor('one').request('/api/summary');
await manager.transportFor('local').request('/api/summary',{background:true});
const hints = calls.slice(1).map(c=>c.hint);
manager.dispose();
console.log(JSON.stringify({hints}));
""", {})
        self.assertEqual(result['hints'], ['0'] * 9 + [None, None])

    def test_deploy_syntax_preflight_atomic_rollback_health_and_gates(self):
        subprocess.run(['bash','-n',str(ROOT/'.tower/deploy.sh')],check=True, capture_output=True)
        text = (ROOT/'.tower/deploy.sh').read_text()
        for fragment in ('deploy_cloud_relay()', 'TOWER_DEPLOY_SKIP_RELAY', 'TOWER_DEPLOY_SKIP_CLOUD',
                         '/opt/tower-relay', '.staging-tatai.', '--exclude \'__pycache__/\'',
                         "--exclude '*.pyc'", '/usr/bin/python3 -B', 'feature_version=(3, 10)',
                         'import tatai.remote.relay_server', 'import tatai.remote.broker_store',
                         'mv "$staging" tatai', 'mv "$backup" tatai', 'trap rollback EXIT',
                         'systemctl restart tower-relay.service', 'http://127.0.0.1:50560/healthz',
                         "payload.get('ok') is True", "payload.get('broker_v1') is True", '+ 15'):
            self.assertIn(fragment,text)
        self.assertLess(text.index('    deploy_cloud_relay\n'),text.index('"$shell_dir/" "$cloud_host:$cloud_root/"'))


class PeerMirrorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.w = worker()
        self.w._mirror_enabled = True
        await self.w._broker_keys([ChannelKeyReceived(BrokerScope.OWNER,C,1,KEY,G.READ)])

    async def publish(self, topic, doc, seq=1, kind=K.SNAPSHOT, epoch=1, key=KEY, chunk_size=100):
        tid = bc.topic_id_for(key,topic)
        blob = bc.seal_broker_blob(key,self.w.agent_id,C,tid,epoch,seq,kind,json.dumps(doc).encode())
        chunks = bc.split_broker_chunks(blob,chunk_size)
        for i in reversed(range(len(chunks))):
            await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_data(
                C,tid,seq,epoch,kind,i,len(chunks),chunks[i])))

    async def test_list_snapshot_delta_messages_meta_singleflight_and_fallback(self):
        await self.publish('board:sessions', {'sessions':[{'session_id':'one'}],'sessions_rev':'r1','rev':'r1'})
        await self.publish('board:sessions', {'delta':True,'base_rev':'r1','rev':'r2','sessions_rev':'r2',
            'upserts':[{'session_id':'two'}],'removed':['one'],'order':['two']},2,K.DELTA)
        self.assertEqual(self.w._broker_topics['board:sessions']['doc']['sessions'],[{'session_id':'two'}])
        task1 = asyncio.create_task(self.w._broker_get('session:one:messages',2))
        task2 = asyncio.create_task(self.w._broker_get('session:one:messages',2))
        await asyncio.sleep(0)
        requests = [envelope.parse_envelope(call.args[0]) for call in self.w._ws.send.call_args_list]
        self.assertEqual(sum(e.flags==F.FETCH_ONCE for e in requests),1)
        await self.publish('session:one:messages',{'messages':[{'text':'first'}]})
        self.assertEqual(await task1,await task2)
        self.w._viewer_active = True
        await self.w._broker_sub('session:one:messages',F.SUBSCRIBE)
        await self.publish('session:one:messages',{'delta':True,'base_count':1,'append':[{'text':'second'}]},2,K.DELTA)
        self.assertEqual(len((await self.w._broker_get('session:one:messages',1))['messages']),2)
        await self.w._broker_sub('session:one:meta',F.FETCH_ONCE)
        await self.w._broker_sub('session:one:meta',F.SUBSCRIBE)
        await self.publish('session:one:meta',{'session_id':'one','questions':[]})
        self.assertEqual((await self.w._broker_get('session:one:meta',1))['session_id'],'one')
        for path in ('/api/sessions?include_archived=1','/api/sessions?include_archived=0&search=foo',
                     '/api/sessions/one/messages?offset=1','/api/sessions?include_archived=0&detail=full'):
            self.assertIsNone(self.w._broker_path(path))

    async def test_sliding_window_delta_and_invalid_baseline_resync(self):
        topic = 'session:one:messages'
        await self.w._broker_sub(topic, F.SUBSCRIBE)
        await self.publish(topic, {'messages': [1, 2, 3], 'window_start': 7})
        await self.publish(topic, {'base_count': 3, 'base_window_start': 7, 'trim_head': 1,
                                  'append': [4], 'window_start': 8, 'delta': True}, 2, K.DELTA)
        doc = self.w._broker_topics[topic]['doc']
        self.assertEqual(doc, {'messages': [2, 3, 4], 'window_start': 8})
        for control in ({'base_window_start': 7}, {'trim_head': -1}, {'trim_head': 4},
                        {'trim_head': True}, {'base_count': True}, {'append': {}}, {'window_start': 10}):
            with self.subTest(control=control):
                await self.publish(topic, {'base_count': 3, 'base_window_start': 8, 'trim_head': 1,
                                          'append': [5], 'window_start': 9, **control}, 3, K.DELTA)
                self.assertEqual(self.w._broker_topics[topic]['doc'], doc)
                self.assertEqual(envelope.parse_envelope(self.w._ws.send.call_args.args[0]).since_seq, 0)

    async def test_messages_path_hot_and_cold_split(self):
        base = '/api/sessions/one/messages'
        for suffix in ('', '?tail=40&pv=3', '?since=40&rev=x&stamp=s&ws=2&max_delta=40&tail_fallback=40',
                       '?include_meta=0'):
            self.assertEqual(self.w._broker_path(base + suffix), 'session:one:messages')
        for suffix in ('?include_meta=1', '?before=40', '?final_only=1', '?search=foo', '?include_meta=0&include_meta=1'):
            self.assertIsNone(self.w._broker_path(base + suffix))

    async def test_messages_http_preserves_earlier_history_without_mutating_cache(self):
        topic = 'session:one:messages'
        original = {'messages': [1, 2], 'start': 40, 'window_start': 40,
                    'total': 42, 'stamp': 's', 'revision': 7}
        await self.w._broker_sub(topic, F.SUBSCRIBE)
        await self.publish(topic, original)
        state = self.w._broker_topics[topic]
        cached = state['doc']
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_broker_get', AsyncMock(return_value=cached)), \
             patch.object(self.w, '_request_http', AsyncMock()) as http:
            for ws in (0, 10):
                with self.subTest(ws=ws):
                    status, headers, body = await self.w.request_http(
                        'GET', f'/api/sessions/one/messages?ws={ws}&since=42&stamp=s&rev=7')
                    self.assertEqual(status, 200)
                    self.assertEqual(dict(headers)['x-tower-broker'], 'hit')
                    self.assertEqual(json.loads(body), {**original, 'messages': [], 'start': 42,
                        'window_start': ws, 'has_more': ws > 0, 'delta': False,
                        'unchanged': True, 'window_reset': False})
                    self.assertIs(state['doc'], cached)
                    self.assertEqual(state['doc'], original)
            http.assert_not_awaited()

    async def test_messages_http_changed_earlier_history_splices_tail(self):
        doc = {'messages': [1, 2], 'window_start': 40, 'total': 42, 'stamp': 's', 'revision': 7}
        fallback = (200, (), b'{"delta":true}')
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_broker_get', AsyncMock(return_value=doc)), \
             patch.object(self.w, '_request_http', AsyncMock(return_value=fallback)) as http:
            for query in ('ws=10&since=42&stamp=changed&rev=7',
                          'ws=10&since=42&stamp=s&rev=8',
                          'ws=10&since=41&stamp=s&rev=7',
                          'ws=10&since=42&rev=7', 'ws=10&since=42&stamp=s',
                          'ws=10&since=42&stamp=&rev=7'):
                with self.subTest(query=query):
                    http.reset_mock()
                    path = '/api/sessions/one/messages?' + query
                    response = await self.w.request_http('GET', path)
                    self.assertEqual(response[0], 200)
                    result = json.loads(response[2])
                    self.assertTrue(result['broker_tail_splice'])
                    self.assertEqual(result['window_start'], 10)
                    self.assertEqual(result['start'], 40)
                    http.assert_not_awaited()

    async def test_messages_http_ordinary_tail_hit_is_explicit_reset(self):
        doc = {'messages': [1, 2], 'window_start': 40, 'total': 42, 'stamp': 's', 'revision': 7}
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_broker_get', AsyncMock(return_value=doc)), \
             patch.object(self.w, '_request_http', AsyncMock()) as http:
            for query in ('tail=40', 'ws=40&since=42', 'ws=41&since=42',
                          'ws=invalid&since=42', 'ws=10&since=invalid', 'ws=10'):
                with self.subTest(query=query):
                    status, headers, body = await self.w.request_http(
                        'GET', '/api/sessions/one/messages?' + query)
                    self.assertEqual(status, 200)
                    self.assertEqual(dict(headers)['x-tower-broker'], 'hit')
                    self.assertEqual(json.loads(body), {**doc, 'delta': False,
                        'unchanged': False, 'window_reset': True})
                    self.assertNotIn('window_reset', doc)
            http.assert_not_awaited()

    async def test_messages_http_known_list_stamp_never_bypasses_cache(self):
        doc = {'messages': [1, 2], 'window_start': 40, 'total': 42, 'stamp': 'old', 'revision': 7}
        fallback = (200, (), b'{"messages":[3],"stamp":"new"}')
        for source in ('mirror', 'broker'):
            for expected in ('new', 'old', ''):
                with self.subTest(source=source, expected=expected):
                    self.w._sessions_mirror = {'rows_by_id': {'one': {'content_stamp': expected}}} if source == 'mirror' else None
                    self.w._broker_topics['board:sessions'] = {'doc': {'sessions': [
                        {'session_id': 'other', 'content_stamp': 'unrelated'},
                        {'session_id': 'one', 'content_stamp': expected if source == 'broker' else ''}]}}
                    with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
                         patch.object(self.w, '_ensure_connected', AsyncMock()), \
                         patch.object(self.w, '_broker_get', AsyncMock(return_value=doc)), \
                         patch.object(self.w, '_request_http', AsyncMock(return_value=fallback)) as http:
                        path = '/api/sessions/one/messages?tail=40&pv=3'
                        response = await self.w.request_http('GET', path)
                        self.assertEqual(dict(response[1])['x-tower-broker'], 'hit')
                        self.assertEqual(json.loads(response[2])['stamp'], 'old')
                        http.assert_not_awaited()
                        self.assertNotIn('window_reset', doc)

    async def test_messages_http_new_mirror_stamp_preserves_matching_history(self):
        self.w._sessions_mirror = {'rows_by_id': {'one': {'content_stamp': 'new'}}}
        self.w._broker_topics['board:sessions'] = {'doc': {'sessions': [{'session_id': 'one', 'content_stamp': 'old'}]}}
        doc = {'messages': [1, 2], 'window_start': 40, 'total': 42, 'stamp': 'old', 'revision': 7}
        fallback = (200, (), b'{"delta":true}')
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_broker_get', AsyncMock(return_value=doc)), \
             patch.object(self.w, '_request_http', AsyncMock(return_value=fallback)) as http:
            response = await self.w.request_http('GET', '/api/sessions/one/messages?ws=10&since=42&stamp=old&rev=7')
            self.assertEqual(response[0], 200)
            self.assertTrue(json.loads(response[2])['unchanged'])
            http.assert_not_awaited()
            self.assertNotIn('unchanged', doc)

    async def respond_up_to_date(self, raw):
        request = envelope.parse_envelope(raw)
        if request.flags == F.SUBSCRIBE:
            await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
                C, request.topic_id, request.since_seq, BrokerStatus.UP_TO_DATE)))

    async def test_switch_back_waits_for_latest_snapshot_or_up_to_date(self):
        self.w._viewer_active = True
        one, two = 'session:one:messages', 'session:two:messages'
        initial = {'messages': [{'role': 'assistant', 'text': 'in progress'}]}
        final = {'messages': [{'role': 'assistant', 'text': 'final reply'}]}
        for topic in (one, two):
            await self.w._broker_sub(topic, F.FETCH_ONCE)
            await self.publish(topic, initial)
        self.w._ws.send.side_effect = self.respond_up_to_date
        self.assertEqual(await self.w._broker_get(one, 1), initial)
        self.assertEqual(await self.w._broker_get(two, 1), initial)
        state = self.w._broker_topics[one]
        self.assertFalse(state['subscribed'])
        self.assertEqual(state['seq'], 1)
        # The relay has seq=2 while this unsubscribed viewer still holds seq=1.
        self.w._ws.send.side_effect = None
        self.w._ws.send.reset_mock()
        task = asyncio.create_task(self.w._broker_get(one, 1))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        sent = [envelope.parse_envelope(c.args[0]) for c in self.w._ws.send.call_args_list]
        self.assertEqual([e.flags for e in sent], [F.UNSUBSCRIBE, F.UNSUBSCRIBE, F.SUBSCRIBE])
        self.assertEqual(sent[-1].since_seq, 1)
        await self.publish(one, final, seq=2)
        self.assertEqual(await task, final)
        self.assertEqual(state['seq'], 2)
        # A live subscription is a true cache hit and sends no redundant SUBSCRIBE.
        self.w._ws.send.reset_mock()
        self.assertEqual(await self.w._broker_get(one, 1), final)
        self.w._ws.send.assert_not_awaited()
        self.w._ws.send.side_effect = self.respond_up_to_date
        await self.w._broker_get(two, 1)
        self.w._ws.send.side_effect = None
        self.w._ws.send.reset_mock()
        task = asyncio.create_task(self.w._broker_get(one, 1))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        sent = [envelope.parse_envelope(c.args[0]) for c in self.w._ws.send.call_args_list]
        self.assertEqual(sent[-1].flags, F.SUBSCRIBE)
        self.assertEqual(sent[-1].since_seq, 2)
        await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
            C, state['id'], 2, BrokerStatus.UP_TO_DATE)))
        self.assertIs(await task, state['doc'])
        self.assertEqual(state['doc'], final)

    async def test_watch_switch_releases_both_topics_and_background_is_fetch_once(self):
        self.w._ws.send.side_effect = self.respond_up_to_date
        self.w._viewer_active = True
        for topic in ('session:one:messages', 'session:one:meta', 'session:two:messages'):
            await self.w._broker_sub(topic, F.FETCH_ONCE)
            await self.publish(topic, {'messages': [1]})
        await self.w._broker_get('session:one:messages', 1)
        await self.w._broker_get('session:one:meta', 1)
        self.w._ws.send.reset_mock()
        await self.w._broker_get('session:two:messages', 1)
        sent = [envelope.parse_envelope(c.args[0]) for c in self.w._ws.send.call_args_list]
        self.assertEqual([e.flags for e in sent], [F.UNSUBSCRIBE, F.UNSUBSCRIBE, F.SUBSCRIBE])
        self.assertEqual(self.w._watched_session_id, 'two')
        self.w._ws.send.reset_mock()
        task = asyncio.create_task(self.w._broker_get('session:one:messages', 1, watch=False))
        await asyncio.sleep(0)
        sent = [envelope.parse_envelope(c.args[0]) for c in self.w._ws.send.call_args_list]
        self.assertEqual([e.flags for e in sent], [F.FETCH_ONCE])
        self.assertEqual(self.w._watched_session_id, 'two')
        state = self.w._broker_topics['session:one:messages']
        await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
            C, state['id'], state['seq'], BrokerStatus.UP_TO_DATE)))
        self.assertEqual(await task, {'messages': [1]})
        self.w._reset_broker()
        self.assertIsNone(self.w._watched_session_id)

    async def test_many_session_switches_never_fill_subscribed_budget(self):
        self.w._ws.send.side_effect = self.respond_up_to_date
        self.w._viewer_active = True
        for i in range(40):
            topic = f'session:s{i}:messages'
            await self.w._broker_sub(topic, F.FETCH_ONCE)
            await self.publish(topic, {'messages': [i]})
            self.assertEqual(await self.w._broker_get(topic, 1), {'messages': [i]})
            subscribed = {name for name, state in self.w._broker_topics.items() if state['subscribed']}
            self.assertEqual(subscribed, {'board:summary', 'board:sessions', 'board:approvals', topic})
            self.assertLessEqual(len(self.w._broker_topics), 32)

    async def test_immediate_sync_is_not_lost_and_concurrent_switches_are_serialized(self):
        async def respond(raw):
            env = envelope.parse_envelope(raw)
            await asyncio.sleep(0)
            if env.flags != F.UNSUBSCRIBE:
                await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
                    C, env.topic_id, 0, BrokerStatus.NOT_FOUND)))
        self.w._ws.send.side_effect = respond
        self.w._viewer_active = True
        self.assertEqual(await asyncio.gather(
            self.w._broker_get('session:one:messages', 1),
            self.w._broker_get('session:two:meta', 1)), [None, None])
        self.assertEqual(self.w._watched_session_id, 'two')
        self.assertFalse(self.w._broker_topics['session:one:messages']['subscribed'])
        self.assertTrue(self.w._broker_topics['session:two:meta']['subscribed'])

    async def test_auxiliary_routes_cache_hits_and_null_fallback(self):
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_broker_get', AsyncMock()) as get, \
             patch.object(self.w, '_request_http', AsyncMock(return_value=(200, (), b'fallback'))) as http:
            for leaf in ('questions', 'followup', 'confirmation', 'team'):
                path = '/api/sessions/one/' + leaf
                self.assertEqual(self.w._broker_route(path), ('session:one:meta', leaf))
                get.return_value = {leaf: {'value': leaf}}
                response = await self.w.request_http('GET', path, broker_watch=False)
                self.assertEqual(json.loads(response[2]), {'value': leaf})
                get.assert_awaited_with('session:one:meta', 25.0, watch=False)
                http.assert_not_awaited()
                get.return_value = {leaf: None}
                self.assertEqual((await self.w.request_http('GET', path))[2], b'fallback')
                http.assert_awaited_once()
                http.reset_mock()
                self.assertIsNone(self.w._broker_route(path + '?extra=1'))
            for path in ('/api/approvals', '/api/approvals?state=pending'):
                get.return_value = {'approvals': []}
                self.assertEqual(self.w._broker_route(path), ('board:approvals', None))
                self.assertEqual(json.loads((await self.w.request_http('GET', path))[2]), {'approvals': []})
                http.assert_not_awaited()
            self.assertIsNone(self.w._broker_route('/api/approvals?state=all'))

    async def test_broker_miss_timeout_and_local_timeout_never_passthrough(self):
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_request_http', AsyncMock(return_value=(200, (), b'fallback'))) as http:
            for status in (BrokerStatus.MISS_TIMEOUT, BrokerStatus.NOT_FOUND, BrokerStatus.FORBIDDEN):
                path = '/api/sessions/missing/messages'
                task = asyncio.create_task(self.w.request_http('GET', path))
                await asyncio.sleep(0)
                state = self.w._broker_topics['session:missing:messages']
                await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
                    C, state['id'], 0, status)))
                if status == BrokerStatus.MISS_TIMEOUT:
                    with self.assertRaises(PeerError) as ctx:
                        await task
                    self.assertEqual((ctx.exception.status, ctx.exception.code), (504, 'peer_timeout'))
                    http.assert_not_awaited()
                else:
                    self.assertEqual((await task)[2], b'fallback')
                    http.assert_awaited_once()
                    http.reset_mock()
                await asyncio.sleep(0)
            with self.assertRaises(PeerError) as ctx:
                await self.w.request_http('GET', path, timeout=0.01)
            self.assertEqual(ctx.exception.status, 504)
            http.assert_not_awaited()

    async def test_tail_overlap_drops_signatures_and_gap_falls_back(self):
        original = {'messages': [1, 2], 'window_start': 40, 'total': 42,
                    'window_sig': 'x', 'prefix_sig': 'y', 'prefix_sig_v2': 'z'}
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_broker_get', AsyncMock(return_value=original)), \
             patch.object(self.w, '_request_http', AsyncMock(return_value=(200, (), b'fallback'))) as http:
            response = await self.w.request_http('GET', '/api/sessions/one/messages?ws=10&since=41')
            doc = json.loads(response[2])
            self.assertTrue(doc['broker_tail_splice'])
            for key in ('window_sig', 'prefix_sig', 'prefix_sig_v2'):
                self.assertNotIn(key, doc)
                self.assertIn(key, original)
            http.assert_not_awaited()
            for since in (39, 40):
                response = await self.w.request_http('GET', f'/api/sessions/one/messages?ws=10&since={since}')
                self.assertEqual(response[2], b'fallback')
            self.assertEqual(http.await_count, 2)

    async def test_rotation_unsubscribes_before_resubscribe_and_revoke_clears(self):
        old_ids = [state['id'] for state in self.w._broker_topics.values()]
        self.w._ws.send.reset_mock()
        await self.w._broker_keys([ChannelKeyReceived(BrokerScope.OWNER,C,2,b'n'*32,G.READ)])
        sent = [envelope.parse_envelope(call.args[0]) for call in self.w._ws.send.call_args_list]
        self.assertEqual([e.flags for e in sent],[F.UNSUBSCRIBE]*3+[F.SUBSCRIBE]*3)
        self.assertEqual([e.topic_id for e in sent[:3]],old_ids)
        self.assertNotIn(sent[3].topic_id,old_ids)
        await self.w._broker_keys([ChannelKeyReceived(BrokerScope.OWNER,C,2,b'n'*32,G.REVOKE)])
        self.assertIsNone(self.w._broker_grant)
        self.assertFalse(self.w._broker_topics)

    async def test_zero_snapshot_and_orphan_delta_resync(self):
        await self.publish('board:sessions',{'delta':True,'base_rev':'r0','rev':'r1',
            'sessions_rev':'r1','upserts':[],'removed':[]},1,K.DELTA)
        self.assertIsNone(self.w._broker_topics['board:sessions']['doc'])
        self.assertEqual(envelope.parse_envelope(self.w._ws.send.call_args.args[0]).since_seq,0)
        await self.publish('board:sessions',{'sessions':[],'sessions_rev':'r0'},0)
        self.assertEqual(self.w._broker_topics['board:sessions']['seq'],0)
        self.assertEqual((await self.w._broker_get('board:sessions',1))['sessions'],[])

    async def test_write_search_archive_and_legacy_fallback(self):
        with patch.object(self.w, '_begin_demand'), patch.object(self.w, '_end_demand'), \
             patch.object(self.w, '_ensure_connected', AsyncMock()), \
             patch.object(self.w, '_request_http', AsyncMock(return_value=(200, (), b'{}'))) as http:
            for method, path in [('POST', '/api/sessions/one/followup'),
                                 ('GET', '/api/sessions?include_archived=1'),
                                 ('GET', '/api/sessions?search=foo')]:
                self.assertEqual((await self.w.request_http(method, path))[0], 200)
            self.assertEqual(http.await_count, 3)
            self.w._reset_broker()
            self.assertEqual((await self.w.request_http('GET', '/api/summary'))[0], 200)
            self.assertEqual(http.await_count, 4)

    async def test_inactive_fetch_refreshes_and_failure_resolves_singleflight(self):
        await self.w._broker_sub('session:one:meta', F.FETCH_ONCE)
        await self.publish('session:one:meta', {'session_id': 'one'})
        task = asyncio.create_task(self.w._broker_get('session:one:meta', 2))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        state = self.w._broker_topics['session:one:meta']
        await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
            C, state['id'], 1, 0)))
        self.assertEqual(await task, {'session_id': 'one'})
        task = asyncio.create_task(self.w._broker_get('session:missing:meta', 2))
        await asyncio.sleep(0)
        state = self.w._broker_topics['session:missing:meta']
        await self.w._broker_receive(envelope.parse_envelope(envelope.encode_client_broker_sync(
            C, state['id'], 0, 404)))
        self.assertIsNone(await task)

    async def test_loopback_relay_real_ciphertext_cache_repeated_http_zero_passthrough(self):
        from websockets.asyncio.client import connect
        server = RelayServer(listen_port=0,relay_hosts=('localhost',))
        await server.start()
        self.addAsyncCleanup(server.stop)
        identity = Identity.generate()
        w = worker(identity)
        w._mirror_enabled = True
        base = f'ws://127.0.0.1:{server.bound_port}/v1/'
        async with connect(base+'agent',additional_headers={'X-Tower-Broker':'1'}) as agent:
            challenge = envelope.parse_envelope(await agent.recv())
            await agent.send(envelope.sign_relay_auth(identity,'localhost',challenge.nonce))
            ready = envelope.parse_envelope(await agent.recv())
            self.assertEqual(envelope.parse_envelope(await agent.recv()).type,E.BROKER_CAP)
            async with connect(base+'client') as client:
                await client.send(envelope.encode_client_open(ready.agent_id))
                opened = envelope.parse_envelope(await agent.recv())
                self.assertEqual(envelope.parse_envelope(await client.recv()).type,E.CLIENT_OPENED)
                await agent.send(envelope.encode_conn(E.CONN_READY,opened.conn_id))
                await agent.send(envelope.encode_broker_grant(opened.conn_id,C,G.READ))
                await agent.send(envelope.encode_ping(E.PING,bytes(8)))
                self.assertEqual(envelope.parse_envelope(await agent.recv()).type,E.PONG)
                for topic,doc in [('board:summary',{'totalCount':1}),('board:sessions',
                        {'sessions':[{'session_id':'one'}],'sessions_rev':'r1','rev':'r1'})]:
                    tid = bc.topic_id_for(KEY,topic)
                    blob = bc.seal_broker_blob(KEY,w.agent_id,C,tid,1,1,1,json.dumps(doc).encode())
                    await agent.send(envelope.encode_broker_pub(C,tid,1,1,1,0,1,blob))
                await agent.send(envelope.encode_ping(E.PING,bytes(8)))
                self.assertEqual(envelope.parse_envelope(await agent.recv()).type,E.PONG)
                w._ws = client
                await w._broker_keys([ChannelKeyReceived(BrokerScope.OWNER,C,1,KEY,G.READ)])
                for _ in range(4):
                    await w._broker_receive(envelope.parse_envelope(await asyncio.wait_for(client.recv(),2)))
                with patch.object(w,'_begin_demand'),patch.object(w,'_end_demand'), \
                     patch.object(w,'_ensure_connected',AsyncMock()), \
                     patch.object(w,'_request_http',AsyncMock(side_effect=AssertionError('HTTP passthrough'))) as http:
                    for _ in range(5):
                        for path in ('/api/summary','/api/sessions?detail=slim&include_archived=0'):
                            status,headers,body = await w.request_http('GET',path)
                            self.assertEqual(status,200)
                            self.assertEqual(dict(headers)['x-tower-broker'],'hit')
                    http.assert_not_called()
                self.assertGreater(server.broker_store.cached_bytes,0)


if __name__ == '__main__':
    unittest.main()
