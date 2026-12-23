"""Persistent Todo sink outbox and acknowledged per-session state."""
from __future__ import annotations

import json
import time

from tatai.storage.db import open_db, write_transaction

from .client import MAX_BYTES, MAX_EVENTS, NODES, OUTCOMES, encode_batch, encode_json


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
                or key != f'tower:{node}:{session_id}'
                or not isinstance(event_id, str) or not event_id.strip()
                or type(seq) is not int or seq < 1 or event_type not in ('upsert', 'close')):
            raise ValueError('Invalid Todo event identity')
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
                    payload_json = excluded.payload_json, fingerprint = excluded.fingerprint,
                    attempts = 0, next_retry_at = excluded.next_retry_at, last_error = '',
                    updated_at = excluded.updated_at
            """, (key, event_id, seq, event_type, trigger, node, session_id,
                  payload.decode('utf-8'), fingerprint, now, now, now))
            return {'action': 'coalesced' if old else 'enqueued', 'event_id': event_id}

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
                key = item['canonical_key']
                event_id = item['event_id']
                result = results_by_id.get(event_id)
                if isinstance(result, dict):
                    if result.get('canonical_key', key) != key:
                        continue
                    outcome = result.get('outcome')
                else:
                    outcome = result
                if not isinstance(outcome, str) or outcome not in OUTCOMES:
                    continue
                if ((outcome == 'upserted' and item['event_type'] != 'upsert')
                        or (outcome == 'closed' and item['event_type'] != 'close')):
                    continue
                deleted = conn.execute("""
                    DELETE FROM todo_sink_outbox WHERE canonical_key = ? AND event_id = ?
                """, (key, event_id)).rowcount
                counts['removed'] += deleted
                counts[outcome] += 1
                if outcome == 'rejected_unsafe':
                    rejected += deleted
                elif (outcome == 'upserted'
                      or (item['event_type'] == 'close' and outcome in ('closed', 'ignored_stale'))):
                    # A replaced outbox row can still have reached the receiver.
                    _record_delivery(conn, item, now)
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
                      item['canonical_key'], item['event_id'])).rowcount
        return updated

    def next_due_delay(self, now=None) -> float | None:
        now = time.time() if now is None else now
        with open_db(self.data_dir) as conn:
            due = conn.execute('SELECT MIN(next_retry_at) FROM todo_sink_outbox').fetchone()[0]
        return None if due is None else max(0.0, due - now)


def _outbox_item(row):
    item = dict(row)
    item['event'] = json.loads(item['payload_json'])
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
            pushed_active = excluded.pushed_active, last_event_seq = excluded.last_event_seq,
            last_event_type = excluded.last_event_type, last_trigger_reason = excluded.last_trigger_reason,
            last_tier = CASE WHEN excluded.pushed_active THEN excluded.last_tier ELSE last_tier END,
            last_fingerprint = CASE WHEN excluded.pushed_active
                THEN excluded.last_fingerprint ELSE last_fingerprint END,
            last_pushed_at = excluded.last_pushed_at, updated_at = excluded.updated_at
        WHERE excluded.last_event_seq > last_event_seq
           OR (excluded.last_event_seq = last_event_seq
               AND (excluded.last_event_type = 'close' OR last_event_type = 'upsert'))
    """, (item['canonical_key'], item['session_id'], item['node'], active, item['event_seq'],
          event_type, event.get('tier', '') if active else '', item['trigger_reason'],
          item['fingerprint'] if active else '', now, now))
