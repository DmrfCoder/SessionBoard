"""SQLite truth source with atomic event/state updates and scoped credentials."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from .contracts import (ControlIntent, NodeStatus, OrchestrationEvent, RunRecord, TaskNode)


_RUN_JSON = {"spec": "spec_json", "meta": "meta_json"}
_NODE_JSON = {"deps": "deps_json", "scope": "scope_json", "receipt": "receipt_json"}
_NODE_EXTRA_COLUMNS = (
    ("session_mode", "TEXT NOT NULL DEFAULT 'auto'"),
    ("started_at", "REAL NOT NULL DEFAULT 0.0"),
    ("finished_at", "REAL NOT NULL DEFAULT 0.0"),
    ("duration_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("cached_input_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("model", "TEXT NOT NULL DEFAULT ''"),
    ("host", "TEXT NOT NULL DEFAULT ''"),
    ("attempt", "INTEGER NOT NULL DEFAULT 1"),
    ("rotation_reason", "TEXT NOT NULL DEFAULT ''"),
    ("handoff_id", "TEXT NOT NULL DEFAULT ''"),
    ("control_channel", "TEXT NOT NULL DEFAULT ''"),
)


def _columns(record, mapping):
    return {mapping.get(key, key): json.dumps(value) if key in mapping else value
            for key, value in record.to_dict().items()}


def _decode(row, cls, mapping):
    if row is None:
        return None
    data = dict(row)
    for key, column in mapping.items():
        data[key] = json.loads(data.pop(column))
    return cls.from_dict(data)


class OrchestrationStore:
    @staticmethod
    def completed_node_ids_readonly(db_path, run_id):
        """Read same-run completed nodes without creating or initializing a database."""
        db_path = Path(db_path)
        if not run_id or not db_path.exists():
            return set()
        uri = db_path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return {row[0] for row in db.execute(
                "SELECT node_id FROM orch_nodes WHERE run_id=? AND status='completed'",
                (run_id,))}

    def __init__(self, db_path):
        self.db_path = os.fspath(db_path)
        self._lock = threading.RLock()
        self._depth = 0
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
            fd = os.open(self.db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(self.db_path, 0o600)
        self._db = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript('''
            CREATE TABLE IF NOT EXISTS orch_runs (
                run_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL, status TEXT NOT NULL,
                delivery_state TEXT NOT NULL, coordinator_role TEXT NOT NULL,
                spec_json TEXT NOT NULL, meta_json TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS orch_nodes (
                node_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES orch_runs(run_id),
                parent_node_id TEXT, deps_json TEXT NOT NULL, task_kind TEXT NOT NULL,
                side_effect_class TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                external_handle TEXT NOT NULL, role_id TEXT NOT NULL, scope_json TEXT NOT NULL,
                work_dir TEXT NOT NULL, base_tree_sha TEXT NOT NULL, status TEXT NOT NULL,
                review_tier TEXT NOT NULL, receipt_json TEXT NOT NULL, error TEXT NOT NULL,
                session_mode TEXT NOT NULL DEFAULT 'auto',
                started_at REAL NOT NULL DEFAULT 0.0,
                finished_at REAL NOT NULL DEFAULT 0.0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL DEFAULT '',
                host TEXT NOT NULL DEFAULT '',
                attempt INTEGER NOT NULL DEFAULT 1,
                rotation_reason TEXT NOT NULL DEFAULT '',
                handoff_id TEXT NOT NULL DEFAULT '',
                control_channel TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS orch_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES orch_runs(run_id), node_id TEXT,
                event_kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS orch_step_tokens (
                token TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES orch_runs(run_id),
                root_session_id TEXT NOT NULL, node_id TEXT, role_id TEXT NOT NULL,
                is_coordinator INTEGER NOT NULL, allow_submit_result INTEGER NOT NULL DEFAULT 0, expires_at REAL NOT NULL,
                revoked INTEGER NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS orch_blackboard (
                root_session_id TEXT PRIMARY KEY,
                version INTEGER NOT NULL DEFAULT 1,
                payload_json TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS orch_handoffs (
                handoff_id TEXT PRIMARY KEY,
                root_session_id TEXT NOT NULL,
                run_id TEXT NOT NULL DEFAULT '',
                from_role TEXT NOT NULL DEFAULT '',
                to_role TEXT NOT NULL DEFAULT '',
                artifact_path TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS orch_nodes_run ON orch_nodes(run_id);
            CREATE INDEX IF NOT EXISTS orch_events_run ON orch_events(run_id, seq);
            CREATE INDEX IF NOT EXISTS idx_orch_handoffs_root ON orch_handoffs(root_session_id, created_at);
        ''')
        self._migrate_node_columns()
        with self.transaction():
            columns = {r['name'] for r in self._db.execute('PRAGMA table_info(orch_step_tokens)')}
            if 'allow_submit_result' not in columns:
                self._db.execute('ALTER TABLE orch_step_tokens ADD COLUMN allow_submit_result INTEGER NOT NULL DEFAULT 0')

    def _migrate_node_columns(self):
        existing = {row["name"] for row in self._db.execute("PRAGMA table_info(orch_nodes)").fetchall()}
        for name, ddl in _NODE_EXTRA_COLUMNS:
            if name not in existing:
                self._db.execute("ALTER TABLE orch_nodes ADD COLUMN " + name + " " + ddl)

    @contextmanager
    def transaction(self):
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
                if outer:
                    self._db.execute("COMMIT")
            except BaseException:
                if outer:
                    self._db.execute("ROLLBACK")
                raise
            finally:
                self._depth -= 1

    def close(self):
        with self._lock:
            self._db.close()

    def _insert(self, table, values):
        names = list(values)
        self._db.execute("INSERT INTO " + table + " (" + ",".join(names) +
                         ") VALUES (" + ",".join("?" for _ in names) + ")",
                         [values[key] for key in names])

    def create_run(self, run: Optional[RunRecord] = None, **kwargs):
        run = run or RunRecord(**kwargs)
        with self.transaction():
            self._insert("orch_runs", _columns(run, _RUN_JSON))
        return run

    def prepare_step_node(self, root_session_id, default_run_id, *, explicit_run_id=None,
                          requested_node_id=None, parent_node_id=None, role_id='', coordinator=False,
                          turn_seq=0, task_kind='research', scope=(),
                          side_effect_class='read_only_idempotent', idempotency_key='',
                          session_mode='auto', cancel_stale_fn=None, **metadata):
        """Allocate within this session/run without mutating historical nodes."""
        with self.transaction():
            explicit = self.get_run(explicit_run_id) if explicit_run_id else None
            run_id = (explicit_run_id if explicit_run_id and
                      (explicit is None or explicit.root_session_id == root_session_id)
                      else default_run_id)
            run = self.get_run(run_id)
            if run is not None and run.root_session_id != root_session_id:
                raise ValueError('invalid run scope')
            if run is None:
                if cancel_stale_fn:
                    cancel_stale_fn(self, root_session_id, run_id)
                self.create_run(RunRecord(run_id, root_session_id,
                    coordinator_role=role_id if coordinator else '', meta={'turn_seq': turn_seq}))
            existing = self.get_node(requested_node_id) if requested_node_id else None
            reallocated = existing is not None and existing.run_id != run_id
            node_id = uuid.uuid4().hex if reallocated else requested_node_id or uuid.uuid4().hex
            if existing is None or reallocated:
                parent = self.get_node(parent_node_id) if parent_node_id else None
                parent_id = parent.node_id if parent and parent.run_id == run_id else None
                self.add_nodes(run_id, [TaskNode(node_id, parent_node_id=parent_id, role_id=role_id, task_kind=task_kind,
                    scope=list(scope), side_effect_class=side_effect_class,
                    idempotency_key=idempotency_key or requested_node_id or node_id,
                    session_mode=session_mode)])
            self.update_node(node_id, status=NodeStatus.RUNNING, role_id=role_id,
                             task_kind=task_kind, **metadata)
            if reallocated:
                self.append_event(run_id, 'node_scope_reallocated', {
                    'requested_node_id': requested_node_id, 'previous_run_id': existing.run_id,
                    'allocated_node_id': node_id}, node_id)
            return run_id, node_id

    def get_run(self, run_id):
        with self._lock:
            row = self._db.execute("SELECT * FROM orch_runs WHERE run_id=?", (run_id,)).fetchone()
            return _decode(row, RunRecord, _RUN_JSON)

    def settle_chunk_parent(self, run_id, parent_node_id, *, status, summary='', verdict='', error=''):
        """Settle a same-run chunk container, leaving all execution telemetry on leaves."""
        from .contracts import StepReceipt
        with self.transaction():
            parent = self.get_node(parent_node_id)
            if not parent or parent.run_id != run_id or not any(
                    n.parent_node_id == parent_node_id for n in self.list_nodes(run_id)):
                return None
            status = NodeStatus(status)
            receipt = StepReceipt(node_id=parent_node_id, status=status, summary=summary, verdict=verdict)
            return self.update_node(parent_node_id, status=status, receipt=receipt,
                                    error=error, finished_at=time.time())

    def update_run(self, run_id, **changes):
        with self.transaction():
            current = self.get_run(run_id)
            if current is None:
                raise KeyError(run_id)
            run = replace(current, **dict(changes, updated_at=time.time()))
            self._update("orch_runs", "run_id", run_id, _columns(run, _RUN_JSON))
            return run

    def _update(self, table, key, identifier, values):
        values.pop(key)
        self._db.execute("UPDATE " + table + " SET " +
                         ",".join(name + "=?" for name in values) + " WHERE " + key + "=?",
                         list(values.values()) + [identifier])

    def add_nodes(self, run_id, nodes):
        nodes = [TaskNode.from_dict(n) if isinstance(n, dict) else n for n in nodes]
        with self.transaction():
            if self.get_run(run_id) is None:
                raise KeyError(run_id)
            existing = self.list_nodes(run_id)
            ids = {n.node_id for n in existing}
            new_ids = [n.node_id for n in nodes]
            if len(set(new_ids)) != len(new_ids) or ids.intersection(new_ids):
                raise ValueError("duplicate node identifier")
            for node in nodes:
                if not node.node_id or (node.run_id and node.run_id != run_id):
                    raise ValueError("node belongs to another run or has no identifier")
            graph = {n.node_id: list(n.deps) for n in existing + nodes}
            self._validate_dag(graph)
            for node in nodes:
                if node.parent_node_id and node.parent_node_id not in graph:
                    raise ValueError("missing parent node")
            result = [replace(n, run_id=run_id) for n in nodes]
            for node in result:
                self._insert("orch_nodes", _columns(node, _NODE_JSON))
            return result

    @staticmethod
    def _validate_dag(graph):
        remaining = {key: set(deps) for key, deps in graph.items()}
        missing = {key: sorted(deps - graph.keys()) for key, deps in remaining.items() if deps - graph.keys()}
        if missing:
            raise ValueError("missing dependency: " + repr(missing))
        while remaining:
            ready = {key for key, deps in remaining.items() if not deps}
            if not ready:
                raise ValueError("dependency cycle: " + ", ".join(remaining))
            remaining = {key: deps - ready for key, deps in remaining.items() if key not in ready}

    def get_node(self, node_id):
        with self._lock:
            row = self._db.execute("SELECT * FROM orch_nodes WHERE node_id=?", (node_id,)).fetchone()
            return _decode(row, TaskNode, _NODE_JSON)

    def list_nodes(self, run_id):
        with self._lock:
            rows = self._db.execute("SELECT * FROM orch_nodes WHERE run_id=? ORDER BY rowid",
                                    (run_id,)).fetchall()
            return [_decode(row, TaskNode, _NODE_JSON) for row in rows]

    def update_node(self, node_id, **changes):
        if set(changes).intersection({"node_id", "run_id", "deps", "parent_node_id"}):
            raise ValueError("graph identity and dependencies are immutable")
        with self.transaction():
            current = self.get_node(node_id)
            if current is None:
                raise KeyError(node_id)
            node = replace(current, **dict(changes, updated_at=time.time()))
            self._update("orch_nodes", "node_id", node_id, _columns(node, _NODE_JSON))
            return node

    def append_event(self, run_id, event_kind, payload=None, node_id=None):
        event = OrchestrationEvent(run_id, event_kind, node_id, payload or {})
        with self.transaction():
            values = _columns(event, {"payload": "payload_json"})
            values.pop("seq")
            self._insert("orch_events", values)
            event.seq = self._db.execute("SELECT last_insert_rowid()").fetchone()[0]
        return event

    def list_events(self, run_id, after_seq=0):
        with self._lock:
            rows = self._db.execute("SELECT * FROM orch_events WHERE run_id=? AND seq>? ORDER BY seq",
                                    (run_id, after_seq)).fetchall()
            return [_decode(row, OrchestrationEvent, {"payload": "payload_json"}) for row in rows]

    def issue_step_token(self, run_id, root_session_id=None, node_id=None, role_id="",
                         is_coordinator=False, ttl_seconds=300, expires_at=None, allow_submit_result=False):
        with self.transaction():
            run = self.get_run(run_id)
            if run is None:
                raise KeyError(run_id)
            root_session_id = root_session_id or run.root_session_id
            if root_session_id != run.root_session_id or not role_id:
                raise ValueError("invalid token scope")
            node = self.get_node(node_id) if node_id else None
            if node_id and (node is None or node.run_id != run_id or node.role_id != role_id):
                raise ValueError("invalid node scope")
            if is_coordinator and role_id != run.coordinator_role:
                raise ValueError("invalid coordinator scope")
            if not is_coordinator and node is None:
                raise ValueError("worker token requires a node")
            token = secrets.token_urlsafe(32)
            now = time.time()
            self._insert("orch_step_tokens", dict(token=token, run_id=run_id,
                root_session_id=root_session_id, node_id=node_id, role_id=role_id,
                is_coordinator=int(is_coordinator), allow_submit_result=int(bool(allow_submit_result)), expires_at=expires_at if expires_at is not None
                else now + ttl_seconds, revoked=0, created_at=now))
            return token

    def validate_step_token(self, token, **scope):
        with self._lock:
            row = self._db.execute("SELECT * FROM orch_step_tokens WHERE token=?", (token,)).fetchone()
            if row is None or row["revoked"] or row["expires_at"] <= time.time():
                return None
            result = dict(row)
            if any(key not in result or result[key] != value for key, value in scope.items()):
                return None
            result["is_coordinator"] = bool(result["is_coordinator"])
            result["allow_submit_result"] = bool(result["allow_submit_result"])
            return result

    def revoke_step_token(self, token):
        with self.transaction():
            self._db.execute("UPDATE orch_step_tokens SET revoked=1 WHERE token=?", (token,))

    def record_control_intent(self, run_id, intent):
        if isinstance(intent, dict):
            intent = ControlIntent.from_dict(intent)
        if intent.run_id and intent.run_id != run_id:
            raise ValueError("intent belongs to another run")
        with self.transaction():
            for event in self.list_events(run_id):
                if event.event_kind == "control_intent" and event.payload["intent_id"] == intent.intent_id:
                    return event
            return self.append_event(run_id, "control_intent", intent.to_dict(), intent.node_id or None)

    def list_pending_intents(self, run_id):
        events = self.list_events(run_id)
        applied = {e.payload["intent_id"] for e in events if e.event_kind == "intent_applied"}
        return [ControlIntent.from_dict(e.payload) for e in events
                if e.event_kind == "control_intent" and e.payload["intent_id"] not in applied]
