"""Persistent Todo sink outbox and acknowledged per-session state."""
from __future__ import annotations

import json
import re
import time

from tatai.storage.db import open_db, write_transaction

from .client import MAX_BYTES, MAX_EVENTS, NODES, OUTCOMES, encode_batch, encode_json, outcome_matches_event_type

from .client import (MAX_CHECKPOINTS, CHECKPOINT_OUTCOMES, CHECKPOINT_SUCCESS_OUTCOMES,
                     CHECKPOINT_STALE_OUTCOMES, encode_checkpoint_batch)

from .schema import canonical_key_for, is_watch_canonical_key


def checkpoint_key_for(node, session_id) -> str:
    return f'{node}:{session_id}'


def fact_store_key_for(node, session_id):
    return 'fact:' + canonical_key_for(node, session_id)


def storage_key_for_event(event):
    return (fact_store_key_for(event['node'], event['session_id'])
            if event['event_type'] == 'fact' else event['canonical_key'])


class TodoSinkStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir

    def next_event_seq(self, now=None) -> int:
        now = time.time() if now is None else now
        with open_db(self.data_dir) as conn, write_transaction(conn):
            previous = conn.execute(
                "SELECT value_int FROM todo_sink_meta WHERE key = 'last_event_seq'"
            ).fetchone()
            seq = max(int(now * 1000), (previous['value_int'] if previous else 0) + 1)
            conn.execute("""
                INSERT INTO todo_sink_meta(key, value_int, updated_at)
                VALUES ('last_event_seq', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_int = excluded.value_int, updated_at = excluded.updated_at
            """, (seq, now))
            return seq

    def enqueue_event(self, event, *, fingerprint='', now=None) -> dict:
        now = time.time() if now is None else now
        key = event['canonical_key']
        event_id = event['event_id']
        seq = event['event_seq']
        event_type = event['event_type']
        trigger = event['trigger_reason']
        node = event['node']
        session_id = event['session_id']
        if (not isinstance(node, str) or node not in NODES
                or not isinstance(session_id, str) or not session_id
                or not (key == canonical_key_for(node, session_id) or
                        (event_type in ('upsert', 'close') and is_watch_canonical_key(key)))
                or not isinstance(event_id, str) or not event_id.strip()
                or type(seq) is not int or seq < 1 or event_type not in ('upsert', 'close', 'fact')):
            raise ValueError('Invalid Todo event identity')
        if event_type == 'upsert' and (
                (trigger == 'external_watch' and not is_watch_canonical_key(key))
                or (trigger != 'external_watch' and key != canonical_key_for(node, session_id))):
            raise ValueError('Invalid Todo upsert key')
        key = storage_key_for_event(event)
        payload = encode_json(event)
        if len(payload) + len(encode_batch(node, [])) > MAX_BYTES:
            raise ValueError('Todo event exceeds byte limit')

        with open_db(self.data_dir) as conn, write_transaction(conn):
            old = conn.execute("""
                SELECT event_id, event_seq, event_type FROM todo_sink_outbox WHERE canonical_key = ?
            """, (key,)).fetchone()
            if old and seq < old['event_seq']:
                return {'action': 'ignored_stale', 'event_id': old['event_id']}
            if (old and seq == old['event_seq']
                    and (event_type != 'close' or old['event_type'] != 'upsert')):
                return {'action': 'ignored_duplicate', 'event_id': old['event_id']}
            conn.execute("""
                INSERT INTO todo_sink_outbox(
                    canonical_key, event_id, event_seq, event_type, trigger_reason,
                    node, session_id, payload_json, fingerprint, next_retry_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_key) DO UPDATE SET
                    event_id = excluded.event_id, event_seq = excluded.event_seq,
                    event_type = excluded.event_type, trigger_reason = excluded.trigger_reason,
                    node = excluded.node, session_id = excluded.session_id,
                    payload_json = excluded.payload_json, fingerprint = excluded.fingerprint,
                    attempts = 0, next_retry_at = excluded.next_retry_at, last_error = '',
                    updated_at = excluded.updated_at
            """, (key, event_id, seq, event_type, trigger, node, session_id,
                  payload.decode('utf-8'), fingerprint, now, now, now))
            return {'action': 'coalesced' if old else 'enqueued', 'event_id': event_id}

    def drop_outbox_item(self, canonical_key, event_id) -> bool:
        """Discard only the observed outbox version, never a concurrent replacement."""
        with open_db(self.data_dir) as conn, write_transaction(conn):
            return bool(conn.execute(
                'DELETE FROM todo_sink_outbox WHERE canonical_key = ? AND event_id = ?',
                (canonical_key, event_id),
            ).rowcount)

    def drop_unsent_if_unpushed(self, canonical_key) -> dict:
        with open_db(self.data_dir) as conn, write_transaction(conn):
            state = conn.execute("""
                SELECT pushed_active FROM todo_sink_sessions WHERE canonical_key = ?
            """, (canonical_key,)).fetchone()
            if state and state['pushed_active'] == 1:
                return {'was_pushed': True, 'dropped_unsent': False}
            deleted = conn.execute(
                'DELETE FROM todo_sink_outbox WHERE canonical_key = ?', (canonical_key,)
            )
            return {'was_pushed': False, 'dropped_unsent': bool(deleted.rowcount)}

    def get_session_state(self, canonical_key) -> dict | None:
        with open_db(self.data_dir) as conn:
            row = conn.execute(
                'SELECT * FROM todo_sink_sessions WHERE canonical_key = ?', (canonical_key,)
            ).fetchone()
            return dict(row) if row else None

    def get_fact_state(self, node, session_id):
        return self.get_session_state(fact_store_key_for(node, session_id))

    def has_pushed_fact(self, node, session_id):
        state = self.get_fact_state(node, session_id)
        return bool(state and state['last_event_type'] == 'fact')

    def drop_unsent_fact(self, node, session_id):
        with open_db(self.data_dir) as conn, write_transaction(conn):
            deleted = conn.execute('DELETE FROM todo_sink_outbox WHERE canonical_key = ?',
                                   (fact_store_key_for(node, session_id),))
            return bool(deleted.rowcount)

    def list_session_watches(self, node, session_id):
        with open_db(self.data_dir) as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM todo_sink_sessions WHERE node = ? AND session_id = ? "
                "AND canonical_key LIKE 'tower_watch:%' ORDER BY updated_at DESC", (node, session_id))]

    def list_pushed_fact_session_ids(self, node=None):
        sql = ("SELECT DISTINCT session_id FROM todo_sink_sessions "
               "WHERE canonical_key LIKE 'fact:tower:%' AND last_event_type = 'fact'")
        params = ()
        if node is not None:
            sql += ' AND node = ?'
            params = (node,)
        with open_db(self.data_dir) as conn:
            return [row['session_id'] for row in conn.execute(sql + ' ORDER BY session_id', params)]

    def list_pushed_active(self, node=None) -> list[dict]:
        sql = 'SELECT * FROM todo_sink_sessions WHERE pushed_active = 1'
        params = ()
        if node is not None:
            sql += ' AND node = ?'
            params = (node,)
        with open_db(self.data_dir) as conn:
            return [dict(row) for row in conn.execute(sql + ' ORDER BY updated_at DESC', params)]

    def list_pending_outbox(self) -> list[dict]:
        with open_db(self.data_dir) as conn:
            return [_outbox_item(row) for row in conn.execute(
                'SELECT * FROM todo_sink_outbox ORDER BY next_retry_at, event_seq'
            )]

    def get_stats(self) -> dict:
        with open_db(self.data_dir) as conn:
            return dict(conn.execute("""
                SELECT (SELECT COUNT(*) FROM todo_sink_outbox) AS pending,
                       (SELECT COUNT(*) FROM todo_sink_sessions WHERE pushed_active = 1) AS pushed_active,
                       COALESCE((SELECT value_int FROM todo_sink_meta
                                 WHERE key = 'rejected_unsafe'), 0) AS rejected_unsafe
            """).fetchone())

    def claim_due_batch(self, now=None, *, source_node=None, max_events=MAX_EVENTS,
                        max_bytes=MAX_BYTES) -> list[dict]:
        """Snapshot a due batch for one node. The sender may use it after the lease closes."""
        now = time.time() if now is None else now
        max_events = min(max_events, MAX_EVENTS)
        max_bytes = min(max_bytes, MAX_BYTES)
        if max_events < 1 or max_bytes < 1:
            return []
        with open_db(self.data_dir) as conn:
            if source_node is None:
                first = conn.execute("""
                    SELECT node FROM todo_sink_outbox WHERE next_retry_at <= ?
                    ORDER BY next_retry_at, event_seq LIMIT 1
                """, (now,)).fetchone()
                if first is None:
                    return []
                source_node = first['node']
            rows = conn.execute("""
                SELECT * FROM todo_sink_outbox WHERE next_retry_at <= ? AND node = ?
                ORDER BY next_retry_at, event_seq LIMIT ?
            """, (now, source_node, max_events)).fetchall()

        batch = []
        size = len(encode_batch(source_node, []))
        for row in rows:
            added_size = len(row['payload_json'].encode('utf-8')) + bool(batch)
            if size + added_size > max_bytes:
                break
            batch.append(_outbox_item(row))
            size += added_size
        return batch

    def ack_batch_results(self, sent_items, results_by_id, *, now=None) -> dict:
        now = time.time() if now is None else now
        counts = dict.fromkeys(('removed', *sorted(OUTCOMES)), 0)
        rejected = 0
        with open_db(self.data_dir) as conn, write_transaction(conn):
            for item in sent_items:
                wire_key = item['canonical_key']
                key = item.get('store_key', wire_key)
                event_id = item['event_id']
                result = results_by_id.get(event_id)
                if isinstance(result, dict):
                    if result.get('canonical_key', wire_key) != wire_key:
                        continue
                    outcome = result.get('outcome')
                else:
                    outcome = result
                if not isinstance(outcome, str) or outcome not in OUTCOMES:
                    continue
                if not outcome_matches_event_type(item['event_type'], outcome):
                    continue
                deleted = conn.execute("""
                    DELETE FROM todo_sink_outbox WHERE canonical_key = ? AND event_id = ?
                """, (key, event_id)).rowcount
                counts['removed'] += deleted
                counts[outcome] += 1
                if outcome == 'rejected_unsafe':
                    rejected += deleted
                elif (outcome in ('upserted', 'fact_saved')
                      or (item['event_type'] == 'close' and outcome in ('closed', 'ignored_stale'))):
                    # A replaced outbox row can still have reached the receiver.
                    _record_delivery(conn, item, now)
                    if (item['event_type'] == 'close' and item['trigger_reason'] == 'l4_or_excluded'
                            and wire_key == canonical_key_for(item['node'], item['session_id'])):
                        conn.execute('''UPDATE todo_sink_sessions SET last_event_type = 'close',
                            last_trigger_reason = 'l4_or_excluded', last_fingerprint = '', updated_at = ?
                            WHERE canonical_key = ?''',
                            (now, fact_store_key_for(item['node'], item['session_id'])))
            if rejected:
                conn.execute("""
                    INSERT INTO todo_sink_meta(key, value_int, updated_at)
                    VALUES ('rejected_unsafe', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_int = value_int + excluded.value_int, updated_at = excluded.updated_at
                """, (rejected, now))
        return counts

    def mark_batch_retry(self, sent_items, error_text, *, now=None, base_delay=2.0,
                         max_delay=300.0) -> int:
        """Record safe caller-supplied error text for the matching events only."""
        now = time.time() if now is None else now
        updated = 0
        with open_db(self.data_dir) as conn, write_transaction(conn):
            for item in sent_items:
                updated += conn.execute("""
                    UPDATE todo_sink_outbox SET attempts = attempts + 1,
                        next_retry_at = ? + MIN(?, ? * (1 << MIN(attempts + 1, 10))),
                        last_error = ?, updated_at = ?
                    WHERE canonical_key = ? AND event_id = ?
                """, (now, max_delay, base_delay, error_text[:240], now,
                      item.get('store_key', item['canonical_key']), item['event_id'])).rowcount
        return updated

    def next_checkpoint_version(self, node, session_id, *, now=None) -> int:
        now = time.time() if now is None else now
        key = checkpoint_key_for(node, session_id)
        meta_key = f'checkpoint_version:{node}:{session_id}'
        with open_db(self.data_dir) as conn, write_transaction(conn):
            previous = conn.execute("""
                SELECT MAX(version) FROM (
                    SELECT value_int AS version FROM todo_sink_meta WHERE key = ?
                    UNION ALL SELECT checkpoint_version FROM todo_sink_checkpoint_outbox
                        WHERE checkpoint_key = ?
                    UNION ALL SELECT last_acked_version FROM todo_sink_checkpoint_state
                        WHERE checkpoint_key = ?
                )
            """, (meta_key, key, key)).fetchone()[0]
            version = (previous or 0) + 1
            conn.execute("""INSERT INTO todo_sink_meta(key, value_int, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_int = excluded.value_int,
                    updated_at = excluded.updated_at""", (meta_key, version, now))
            return version

    def enqueue_checkpoint(self, checkpoint, *, fingerprint='', now=None) -> dict:
        now = time.time() if now is None else now
        node = checkpoint.get('node')
        session_id = checkpoint.get('session_id')
        version = checkpoint.get('checkpoint_version')
        integrity = checkpoint.get('integrity_sha256')
        if (not isinstance(node, str) or node not in NODES
                or not isinstance(session_id, str) or not session_id.strip()
                or type(version) is not int or version < 1
                or not isinstance(integrity, str) or not re.fullmatch(r'[0-9a-f]{64}', integrity)):
            raise ValueError('Invalid checkpoint identity or integrity digest')
        payload = encode_json(checkpoint)
        if len(encode_checkpoint_batch(node, [checkpoint])) > MAX_BYTES:
            raise ValueError('Checkpoint exceeds byte limit')
        key = checkpoint_key_for(node, session_id)
        restricted = int(checkpoint.get('is_l4') is True or checkpoint.get('privacy_blocked') is True)
        with open_db(self.data_dir) as conn, write_transaction(conn):
            old = conn.execute("""SELECT checkpoint_version, fingerprint
                FROM todo_sink_checkpoint_outbox WHERE checkpoint_key = ?""", (key,)).fetchone()
            if old and version < old['checkpoint_version']:
                return {'action': 'ignored_stale', 'checkpoint_version': old['checkpoint_version']}
            if old and version == old['checkpoint_version'] and fingerprint == old['fingerprint']:
                return {'action': 'ignored_duplicate', 'checkpoint_version': old['checkpoint_version']}
            conn.execute("""INSERT INTO todo_sink_checkpoint_outbox(
                    checkpoint_key, node, session_id, checkpoint_version, payload_json,
                    integrity_sha256, is_restricted, fingerprint, next_retry_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(checkpoint_key) DO UPDATE SET
                    node = excluded.node, session_id = excluded.session_id,
                    checkpoint_version = excluded.checkpoint_version, payload_json = excluded.payload_json,
                    integrity_sha256 = excluded.integrity_sha256, is_restricted = excluded.is_restricted,
                    fingerprint = excluded.fingerprint, attempts = 0,
                    next_retry_at = excluded.next_retry_at, last_error = '', updated_at = excluded.updated_at
            """, (key, node, session_id, version, payload.decode('utf-8'), integrity,
                  restricted, fingerprint, now, now, now))
            return {'action': 'coalesced' if old else 'enqueued', 'checkpoint_version': version}

    def drop_checkpoint_outbox_item(self, node, session_id, checkpoint_version) -> bool:
        with open_db(self.data_dir) as conn, write_transaction(conn):
            return bool(conn.execute("""DELETE FROM todo_sink_checkpoint_outbox
                WHERE checkpoint_key = ? AND checkpoint_version = ?""",
                (checkpoint_key_for(node, session_id), checkpoint_version)).rowcount)

    def get_checkpoint_state(self, node, session_id) -> dict | None:
        with open_db(self.data_dir) as conn:
            row = conn.execute('SELECT * FROM todo_sink_checkpoint_state WHERE checkpoint_key = ?',
                               (checkpoint_key_for(node, session_id),)).fetchone()
            return dict(row) if row else None

    def list_pending_checkpoints(self) -> list[dict]:
        with open_db(self.data_dir) as conn:
            return [_checkpoint_outbox_item(row) for row in conn.execute(
                'SELECT * FROM todo_sink_checkpoint_outbox ORDER BY next_retry_at, updated_at')]

    def claim_due_checkpoint_batch(self, now=None, *, source_node=None,
                                   max_items=MAX_CHECKPOINTS, max_bytes=MAX_BYTES) -> list[dict]:
        now = time.time() if now is None else now
        max_items = min(max_items, MAX_CHECKPOINTS)
        max_bytes = min(max_bytes, MAX_BYTES)
        if max_items < 1 or max_bytes < 1:
            return []
        with open_db(self.data_dir) as conn:
            if source_node is None:
                first = conn.execute("""SELECT node FROM todo_sink_checkpoint_outbox
                    WHERE next_retry_at <= ? ORDER BY next_retry_at, updated_at LIMIT 1""",
                    (now,)).fetchone()
                if first is None:
                    return []
                source_node = first['node']
            rows = conn.execute("""SELECT * FROM todo_sink_checkpoint_outbox
                WHERE next_retry_at <= ? AND node = ? ORDER BY next_retry_at, updated_at LIMIT ?""",
                (now, source_node, max_items)).fetchall()
        batch = []
        size = len(encode_checkpoint_batch(source_node, []))
        for row in rows:
            added_size = len(row['payload_json'].encode('utf-8')) + bool(batch)
            if size + added_size > max_bytes:
                break
            batch.append(_checkpoint_outbox_item(row))
            size += added_size
        return batch

    def ack_checkpoint_batch_results(self, sent_items, results_by_key, *, now=None) -> dict:
        now = time.time() if now is None else now
        counts = dict.fromkeys(('removed', *sorted(CHECKPOINT_OUTCOMES)), 0)
        rejected = 0
        with open_db(self.data_dir) as conn, write_transaction(conn):
            for item in sent_items:
                node, session_id = item['node'], item['session_id']
                version = item['checkpoint_version']
                result = results_by_key.get((node, session_id))
                if not isinstance(result, dict):
                    continue
                outcome = result.get('outcome') or result.get('status')
                if (not isinstance(outcome, str) or outcome not in CHECKPOINT_OUTCOMES
                        or result.get('node', node) != node
                        or result.get('session_id', session_id) != session_id
                        or ('checkpoint_version' in result and
                            (type(result['checkpoint_version']) is not int or
                             result['checkpoint_version'] != version))):
                    continue
                key = checkpoint_key_for(node, session_id)
                deleted = conn.execute("""DELETE FROM todo_sink_checkpoint_outbox
                    WHERE checkpoint_key = ? AND checkpoint_version = ?""", (key, version)).rowcount
                counts['removed'] += deleted
                counts[outcome] += 1
                if outcome == 'rejected_unsafe':
                    rejected += deleted
                elif outcome in CHECKPOINT_SUCCESS_OUTCOMES | CHECKPOINT_STALE_OUTCOMES:
                    conn.execute("""INSERT INTO todo_sink_checkpoint_state(
                            checkpoint_key, node, session_id, last_acked_version, last_fingerprint,
                            last_restricted, last_outcome, last_pushed_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(checkpoint_key) DO UPDATE SET
                            last_acked_version = excluded.last_acked_version,
                            last_fingerprint = excluded.last_fingerprint,
                            last_restricted = excluded.last_restricted, last_outcome = excluded.last_outcome,
                            last_pushed_at = excluded.last_pushed_at, updated_at = excluded.updated_at
                        WHERE excluded.last_acked_version >= last_acked_version
                    """, (key, node, session_id, version, item.get('fingerprint', ''),
                          item.get('is_restricted', 0), outcome, now, now))
            if rejected:
                conn.execute("""INSERT INTO todo_sink_meta(key, value_int, updated_at)
                    VALUES ('checkpoint_rejected_unsafe', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_int = value_int + excluded.value_int,
                        updated_at = excluded.updated_at""", (rejected, now))
        return counts

    def mark_checkpoint_batch_retry(self, sent_items, error_text, *, now=None,
                                    base_delay=2.0, max_delay=300.0) -> int:
        """Retry matching versions only, using safe caller-supplied local error text."""
        now = time.time() if now is None else now
        updated = 0
        with open_db(self.data_dir) as conn, write_transaction(conn):
            for item in sent_items:
                updated += conn.execute("""UPDATE todo_sink_checkpoint_outbox SET
                    attempts = attempts + 1,
                    next_retry_at = ? + MIN(?, ? * (1 << MIN(attempts + 1, 10))),
                    last_error = ?, updated_at = ?
                    WHERE checkpoint_key = ? AND checkpoint_version = ?
                """, (now, max_delay, base_delay, error_text[:240], now,
                      checkpoint_key_for(item['node'], item['session_id']),
                      item['checkpoint_version'])).rowcount
        return updated

    def get_checkpoint_stats(self) -> dict:
        with open_db(self.data_dir) as conn:
            return dict(conn.execute("""SELECT
                (SELECT COUNT(*) FROM todo_sink_checkpoint_outbox) AS pending,
                (SELECT COUNT(*) FROM todo_sink_checkpoint_state) AS acked,
                COALESCE((SELECT value_int FROM todo_sink_meta
                    WHERE key = 'checkpoint_rejected_unsafe'), 0) AS rejected_unsafe
            """).fetchone())

    def next_due_delay(self, now=None) -> float | None:
        now = time.time() if now is None else now
        with open_db(self.data_dir) as conn:
            due = conn.execute('''SELECT MIN(due) FROM (
                SELECT MIN(next_retry_at) AS due FROM todo_sink_outbox
                UNION ALL SELECT MIN(next_retry_at) FROM todo_sink_checkpoint_outbox
            )''').fetchone()[0]
        return None if due is None else max(0.0, due - now)


def _checkpoint_outbox_item(row):
    item = dict(row)
    item['checkpoint'] = json.loads(item['payload_json'])
    return item


def _outbox_item(row):
    item = dict(row)
    item['event'] = json.loads(item['payload_json'])
    item['store_key'] = row['canonical_key']
    item['canonical_key'] = item['event']['canonical_key']
    return item


def _record_delivery(conn, item, now):
    event_type = item['event_type']
    active = int(event_type == 'upsert')
    event = item['event']
    conn.execute("""
        INSERT INTO todo_sink_sessions(
            canonical_key, session_id, node, pushed_active, last_event_seq, last_event_type,
            last_tier, last_trigger_reason, last_fingerprint, last_pushed_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(canonical_key) DO UPDATE SET
            session_id = excluded.session_id, node = excluded.node,
            pushed_active = excluded.pushed_active, last_event_seq = excluded.last_event_seq,
            last_event_type = excluded.last_event_type, last_trigger_reason = excluded.last_trigger_reason,
            last_tier = CASE WHEN excluded.pushed_active THEN excluded.last_tier ELSE last_tier END,
            last_fingerprint = CASE WHEN excluded.pushed_active OR excluded.last_event_type = 'fact'
                THEN excluded.last_fingerprint ELSE last_fingerprint END,
            last_pushed_at = excluded.last_pushed_at, updated_at = excluded.updated_at
        WHERE excluded.last_event_seq > last_event_seq
           OR (excluded.last_event_seq = last_event_seq
               AND (excluded.last_event_type = 'close' OR last_event_type = 'upsert'))
    """, (item.get('store_key', storage_key_for_event(event)), item['session_id'], item['node'], active, item['event_seq'],
          event_type, event.get('tier', '') if active else '', item['trigger_reason'],
          item['fingerprint'] if active or event_type == 'fact' else '', now, now))
