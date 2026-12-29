"""Accept lifecycle notifications and deliver the resulting durable Todo events."""

from collections import Counter, defaultdict, deque
from math import isfinite
import queue
import sqlite3
import threading
import time

from tatai import paths
from tatai.storage.db import db_exists

from .client import (COUNTERS, OUTCOMES, post_tower_events, outcome_matches_event_type,
                     post_tower_checkpoints, CHECKPOINT_SUCCESS_OUTCOMES, CHECKPOINT_OUTCOMES)
from .checkpoint import (build_checkpoint, build_restricted_checkpoint, compute_checkpoint_fingerprint,
                         checkpoint_has_sensitive_content, is_restricted_checkpoint_header,
                         build_checkpoints_payload)
from .config import MAX_HTTP_TIMEOUT_SECONDS, load_ingest_token, load_sink_config
from .evaluator import (
    _explicit_sources, _hidden_deploys, _record_batches, close_fields, evaluate_session_todo, extract_session_context,
    find_superseded_blocked_sessions, list_recent_unarchived_sessions, resolve_session_root,
)
from .schema import (
    build_close_event, build_sanitized_excluded_close_event, build_upsert_event, build_fact_event, is_watch_canonical_key,
    canonical_key_for, compute_event_fingerprint,
)
from .store import TodoSinkStore, fact_store_key_for

_CONFIG_CHECK_SECONDS = 30.0
_NATURAL_REASONS = (None, 'updated', 'completed', 'natural_stop', 'idle')


class TodoSinkService:
    def __init__(self, board, *, data_dir=None, config_path=None, env=None, model_classifier=None,
                 post_fn=None, backoff_base=2.0, backoff_cap=300.0, http_timeout=4.5,
                 startup_reconcile=True, startup_reconcile_delay=2.0, checkpoint_post_fn=None, git_sampler=None):
        self.board = board
        self.store = TodoSinkStore(paths.DATA_DIR if data_dir is None else data_dir)
        self._config_path = config_path
        self._env = env
        self._model_classifier = model_classifier
        self._post = post_tower_events if post_fn is None else post_fn
        self._checkpoint_post = post_tower_checkpoints if checkpoint_post_fn is None else checkpoint_post_fn
        self._git_sampler = git_sampler
        self._last_session_status = {}
        self._backoff_base = max(0.1, backoff_base)
        self._backoff_cap = max(self._backoff_base, backoff_cap)
        self._http_timeout = min(MAX_HTTP_TIMEOUT_SECONDS, max(0.1, http_timeout))
        self._startup_reconcile = bool(startup_reconcile)
        self._startup_reconcile_delay = max(0.0, float(startup_reconcile_delay))
        self._startup_reconcile_at = None
        self._queue = queue.SimpleQueue()
        self._retry_command = None
        self._deferred_commands = deque()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker = None
        self._unsubscribers = []
        self._lifecycle = threading.Lock()
        self._submit_lock = threading.Lock()
        self._operations = threading.RLock()
        self._enabled = self._load_config().enabled

    def _load_config(self):
        return load_sink_config(
            self._config_path, env=self._env, default_port=paths.PORT, data_dir=self.store.data_dir,
        )

    def start(self):
        with self._lifecycle:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop.clear()
            for owner, method, callback in (
                (self.board, 'add_session_observer', self._on_session),
                (getattr(self.board, 'approvals', None), 'subscribe', self._on_approval),
            ):
                subscribe = getattr(owner, method, None)
                if callable(subscribe):
                    unsubscribe = subscribe(callback)
                    if callable(unsubscribe):
                        self._unsubscribers.append(unsubscribe)
            self._startup_reconcile_at = (time.monotonic() + self._startup_reconcile_delay
                                          if self._startup_reconcile else None)
            self._worker = threading.Thread(target=self._run, name='todo-sink-worker', daemon=True)
            self._worker.start()

    def stop(self):
        with self._lifecycle:
            with self._submit_lock:
                self._stop.set()
                self._startup_reconcile_at = None
            for unsubscribe in self._unsubscribers:
                unsubscribe()
            self._unsubscribers.clear()
            worker = self._worker
            self._wake.set()
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)
        elif worker is None and not self._queue.empty():
            # The synchronous driver can be used without starting a worker.
            self.process_pending_events()

    def _on_session(self, sid, kind):
        if kind == 'removed':
            self.notify_session_deleted(sid)
        else:
            self.notify_session_changed(sid, reason=kind)

    def _on_approval(self, event):
        ticket = event.get('ticket') or {}
        sid = ticket.get('session_id')
        if ticket.get('state') in ('approved', 'denied'):
            self.notify_user_replied(sid)
        else:
            self.notify_session_changed(sid, reason='approval_changed')

    def _submit(self, kind, sid, occurred_at=None, **detail):
        if not isinstance(sid, str) or not sid:
            return
        with self._submit_lock:
            if self._enabled and not self._stop.is_set():
                self._queue.put((kind, sid, time.time() if occurred_at is None else occurred_at, detail))
                self._wake.set()

    def notify_session_changed(self, session_id, *, reason=None):
        self._submit('evaluate', session_id, reason=reason)

    def notify_user_replied(self, session_id, *, reason='user_replied', occurred_at=None):
        self._submit('close', session_id, occurred_at, reason='user_replied')

    def notify_user_abandoned(self, session_id, *, reason='user_abandoned', occurred_at=None):
        self._submit('close', session_id, occurred_at, reason='user_abandoned')

    def notify_session_archived(self, session_id, *, archived=True, occurred_at=None):
        if archived:
            self._submit('close', session_id, occurred_at, reason='session_archived')
        else:
            self._submit('evaluate', session_id, occurred_at, reason='unarchived')

    def notify_session_deleted(self, session_id, *, occurred_at=None):
        self.notify_session_archived(session_id, occurred_at=occurred_at)

    def notify_deploy_batch_changed(self, repo_root, batch_id=None, *, state=None, target_branch=None,
                                    source_session_ids=None, occurred_at=None):
        self._submit('deploy', repo_root, occurred_at, batch_id=batch_id, state=state,
                     target_branch=target_branch, source_session_ids=source_session_ids)

    def notify_watch_changed(self, session_id, *, job_id=None, status=None, event_kind=None, occurred_at=None):
        self._submit('watch', session_id, occurred_at)

    def _run(self):
        while True:
            self._wake.clear()
            try:
                processed = self.process_pending_events()
                if self._stop.is_set():
                    if processed.get('enabled') and not processed.get('errors') and not self._queue.empty():
                        continue
                    break
                delivery = None
                reconcile_at = self._startup_reconcile_at
                if reconcile_at is not None and time.monotonic() >= reconcile_at:
                    self._startup_reconcile_at = None
                    reconcile_report = self.reconcile_recent_sessions(days=14, flush=True)
                    delivery = reconcile_report.get('delivery')
                if delivery is None:
                    delivery = self.flush_once()
                delay = self.store.next_due_delay() if delivery.get('pending') or delivery.get('checkpoint_pending') else None
                if delivery.get('backoff') or delivery.get('checkpoint_backoff') or processed.get('errors') or delay == 0:
                    delay = min(self._backoff_base, delay) if delay else self._backoff_base
                wait = _CONFIG_CHECK_SECONDS if delay is None else min(delay, _CONFIG_CHECK_SECONDS)
            except Exception:
                if self._stop.is_set():
                    break
                wait = self._backoff_base
            reconcile_at = self._startup_reconcile_at
            if reconcile_at is not None:
                wait = min(wait, max(0.0, reconcile_at - time.monotonic()))
            self._wake.wait(wait)

    def _pending(self, config):
        return {item['store_key']: item for item in self.store.list_pending_outbox()
                if item['node'] == config.node}

    def _decision(self, sid, config, *, natural=False, live_fact=False, now=None, hidden_deploys=None,
                  include_checkpoint=False, left_running=None):
        return evaluate_session_todo(
            self.board, sid, config=config, allow_natural_followup=natural,
            allow_progress_fact=live_fact, model_classifier=self._model_classifier,
            now=now, hidden_deploys=hidden_deploys, include_checkpoint=include_checkpoint,
            left_running=(self._last_session_status.get(resolve_session_root(self.board, sid)) == 'running'
                          if left_running is None else left_running), git_sampler=self._git_sampler,
        )

    def _explicit_close(self, sid, config, reason):
        ctx = extract_session_context(self.board, sid, blacklist=config.privacy_blacklist, metadata_only=True)
        fields = {key: ctx[key] for key in ('session_id', 'is_l4', 'is_self_meta', 'exclusion_reasons')}
        fields.update(privacy_blocked=bool(ctx.get('privacy_blocked')), exists=bool(ctx.get('exists')),
                      checkpoint_status='archived' if reason == 'session_archived' else 'excluded'
                      if ctx['exclusion_reasons'] else self._last_session_status.get(ctx['session_id'], 'idle'))
        if fields['is_l4'] or fields['privacy_blocked']:
            fields['checkpoint_candidate'] = dict(restricted=True, session_id=ctx['session_id'],
                is_l4=fields['is_l4'], privacy_blocked=fields['privacy_blocked'], exists=fields['exists'])
        if fields['exclusion_reasons']:
            return dict(fields, kind='excluded')
        return dict(fields, kind='close', event_fields=close_fields(reason))

    def _apply_checkpoint(self, candidate, config, now, *, dry_run=False):
        if not candidate or not config.checkpoints_url:
            return 'noop'
        sid = candidate.get('session_id')
        try:
            identity = dict(node=config.node, session_id=sid, checkpoint_version=1, updated_at=max(1, int(now)))
            fields = {key: value for key, value in candidate.items() if key not in ('restricted', 'exists', 'session_id')}
            builder = build_restricted_checkpoint if candidate.get('restricted') else build_checkpoint
            preview = builder(**identity, **fields)
            fingerprint = compute_checkpoint_fingerprint(preview)
        except (ValueError, TypeError, OverflowError, RecursionError):
            return 'noop'
        has_db = not dry_run or db_exists(self.store.data_dir)
        queued = next((item for item in self.store.list_pending_checkpoints()
                       if item['node'] == config.node and item['session_id'] == sid), None) if has_db else None
        state = (self.store.get_checkpoint_state(config.node, sid) or {}) if has_db else {}
        if candidate.get('restricted') and not candidate.get('exists') and not queued and not state:
            return 'noop'
        if ((queued and queued.get('fingerprint') == fingerprint)
                or (not queued and state.get('last_fingerprint') == fingerprint
                    and state.get('last_outcome') in CHECKPOINT_SUCCESS_OUTCOMES)):
            return 'duplicate'
        if not dry_run:
            identity['checkpoint_version'] = self.store.next_checkpoint_version(config.node, sid, now=now)
            cp = builder(**identity, **fields)
            self.store.enqueue_checkpoint(cp, fingerprint=fingerprint, now=now)
        return 'restricted' if is_restricted_checkpoint_header(preview) else 'enqueued'

    def _remember_checkpoint_status(self, decision):
        sid, status = decision['session_id'], decision.get('checkpoint_status')
        if status == 'archived':
            self._last_session_status.pop(sid, None)
        elif status is not None:
            self._last_session_status[sid] = status

    def _apply(self, decision, config, pending, now, occurred_at, *, dry_run=False):
        kind = decision['kind']
        if kind == 'noop':
            return 'noop'
        sid = decision['session_id']
        session_key = canonical_key_for(config.node, sid)
        has_db = not dry_run or db_exists(self.store.data_dir)
        if kind == 'excluded':
            return self._apply_excluded(decision, config, pending, now, occurred_at,
                                        dry_run=dry_run, has_db=has_db)
        if kind in ('upsert', 'fact'):
            source_occurred_at = decision.get('event_occurred_at')
            if (type(source_occurred_at) not in (int, float) or source_occurred_at < 1
                    or (type(source_occurred_at) is float and not isfinite(source_occurred_at))):
                return 'noop'
            occurred_at = source_occurred_at
        # Ordinary close commands can never target an external object or fact namespace.
        key = (fact_store_key_for(config.node, sid) if kind == 'fact' else
               decision.get('canonical_key', session_key) if kind == 'upsert' else session_key)
        queued = pending.get(key)
        state = (self.store.get_session_state(key) or {}) if has_db else {}
        pushed = bool(state.get('pushed_active'))
        fields = decision.get('event_fields', {})
        if kind == 'close':
            if not queued and not pushed:
                return 'noop'
            if fields['trigger_reason'] == 'user_replied' and not decision.get('reconciled'):
                active_tier = queued['event'].get('tier') if queued else state.get('last_tier')
                if active_tier != 'action_now':
                    return 'noop'
        event_args = dict(node=config.node, session_id=sid, ui_base_url=config.ui_base_url,
                          occurred_at=max(0, int(occurred_at)), event_seq=1,
                          is_l4=decision['is_l4'], is_self_meta=decision['is_self_meta'])
        if kind == 'upsert':
            event = build_upsert_event(**event_args, canonical_key=key, **fields)
        elif kind == 'fact':
            event = build_fact_event(**event_args, **fields)
        else:
            event = build_close_event(**event_args, **fields)
        fingerprint = compute_event_fingerprint(event)
        if queued and queued['fingerprint'] == fingerprint:
            return 'duplicate'
        delivered = pushed if kind == 'upsert' else kind == 'fact' and state.get('last_event_type') == 'fact'
        if not queued and delivered and state.get('last_fingerprint') == fingerprint:
            return 'duplicate'
        if not dry_run:
            self._enqueue(event, key, config, pending, now, fingerprint)
        return kind

    def _enqueue(self, event, key, config, pending, now, fingerprint):
        event['event_seq'] = self.store.next_event_seq(now)
        self.store.enqueue_event(event, fingerprint=fingerprint, now=now)
        pending[key] = dict(store_key=key, canonical_key=event['canonical_key'], node=config.node,
                            session_id=event['session_id'], event=event, event_type=event['event_type'],
                            event_seq=event['event_seq'], trigger_reason=event['trigger_reason'], fingerprint=fingerprint)

    def _apply_excluded(self, decision, config, pending, now, occurred_at, *, dry_run, has_db):
        sid = decision['session_id']
        session_key = canonical_key_for(config.node, sid)
        fact_key = fact_store_key_for(config.node, sid)
        state = (self.store.get_session_state(session_key) or {}) if has_db else {}
        fact_pushed = self.store.has_pushed_fact(config.node, sid) if has_db else False
        watches = self.store.list_session_watches(config.node, sid) if has_db else []
        watch_states = {row['canonical_key']: row for row in watches}
        keys = [session_key, *dict.fromkeys([
            *(key for key, item in pending.items() if is_watch_canonical_key(key)
              and item['event']['session_id'] == sid and item['event']['node'] == config.node),
            *watch_states])]
        dropped = bool(pending.get(fact_key))
        if not dry_run:
            dropped = self.store.drop_unsent_fact(config.node, sid) or dropped
            pending.pop(fact_key, None)
        closed = False
        duplicate = False
        for key in keys:
            pushed = (bool(state.get('pushed_active')) or fact_pushed) if key == session_key else bool(
                watch_states.get(key, {}).get('pushed_active'))
            queued = pending.get(key)
            if not pushed:
                dropped = bool(queued) or dropped
                if not dry_run:
                    result = self.store.drop_unsent_if_unpushed(key)
                    dropped = result['dropped_unsent'] or dropped
                    pending.pop(key, None)
                continue
            event = build_sanitized_excluded_close_event(node=config.node, session_id=sid, event_seq=1,
                ui_base_url=config.ui_base_url, canonical_key=key, occurred_at=max(0, int(occurred_at)),
                is_l4=decision['is_l4'], is_self_meta=decision['is_self_meta'])
            fingerprint = compute_event_fingerprint(event)
            if queued and queued['fingerprint'] == fingerprint:
                duplicate = True
                continue
            if not dry_run:
                self._enqueue(event, key, config, pending, now, fingerprint)
            closed = True
        return 'close' if closed else 'dropped' if dropped else 'duplicate' if duplicate else 'noop'

    def _current(self, sid, config, pending):
        key = canonical_key_for(config.node, sid)
        item = pending.get(key)
        if item:
            return item['trigger_reason'], item['event_type'], item['event_seq']
        state = (self.store.get_session_state(key) or {}) if db_exists(self.store.data_dir) else {}
        return state.get('last_trigger_reason'), state.get('last_event_type'), state.get('last_event_seq', 0)

    def _settled(self, sid, config, preferred, now):
        decision = self._decision(sid, config, now=now, include_checkpoint=True)
        if decision['kind'] in ('excluded', 'close') or (
            decision['kind'] == 'upsert' and decision['event_fields']['trigger_reason'] in (
                'waiting_confirmation', 'deploy_blocked', 'deploy_in_progress',
            )
        ):
            return decision
        close = self._explicit_close(sid, config, preferred)
        if decision.get('checkpoint_candidate'):
            close['checkpoint_candidate'] = decision['checkpoint_candidate']
        close['checkpoint_status'] = decision.get('checkpoint_status', close['checkpoint_status'])
        return close

    def _command_decisions(self, command, config, pending, now, *, hidden_deploys=None):
        command_kind, sid, _, detail = command
        if command_kind == 'close':
            # Deleting a hidden worker does not archive its still-visible root.
            if detail['reason'] == 'session_archived' and resolve_session_root(self.board, sid) != sid:
                return
            yield self._explicit_close(sid, config, detail['reason'])
            return
        if command_kind == 'deploy':
            root = sid
            raw_sources = detail['source_session_ids'] or ()
            store = getattr(self.board, 'worktree_store', None)
            batch = None
            if store is not None and detail['batch_id']:
                batch = next((candidate for candidate in _record_batches(store.get_repo_integrator(root))
                              if candidate.get('batch_id') == detail['batch_id']), None)
                if batch is not None:
                    raw_sources = _explicit_sources(batch)
            sources = list(dict.fromkeys(s for s in raw_sources if isinstance(s, str) and s))
            if batch is not None and detail['state'] in ('settled', 'dismissed'):
                for source in sources:
                    yield self._settled(source, config, 'deploy_settled', now)
                if detail['state'] == 'settled':
                    source_roots = {resolve_session_root(self.board, source) for source in sources}
                    for old in find_superseded_blocked_sessions(
                        getattr(self.board, 'worktree_store', None), root, detail['target_branch'],
                        settled_batch_id=detail['batch_id'], exclude_session_ids=sources,
                    ):
                        old_root = resolve_session_root(self.board, old)
                        trigger, event_type, _ = self._current(old_root, config, pending)
                        if old_root not in source_roots and trigger == 'deploy_blocked' and event_type == 'upsert':
                            yield self._settled(old, config, 'superseded', now)
            else:
                for source in sources:
                    decision = self._decision(source, config, live_fact=True, now=now, include_checkpoint=True)
                    yield decision
                    if decision['kind'] not in ('excluded', 'close') and decision.get('progress_fact'):
                        yield decision['progress_fact']
            return

        reason = detail.get('reason')
        decision = self._decision(
            sid, config, natural=command_kind == 'evaluate' and reason in _NATURAL_REASONS,
            live_fact=True, now=now, hidden_deploys=hidden_deploys, include_checkpoint=True,
        )
        trigger, event_type, seq = self._current(decision['session_id'], config, pending)
        if command_kind == 'watch':
            if (decision['kind'] == 'noop' and trigger == 'async_watch' and event_type == 'upsert'
                    and not decision.get('has_active_watch')):
                previous = decision
                decision = self._explicit_close(sid, config, 'watch_completed')
                for key in ('checkpoint_candidate', 'checkpoint_status'):
                    if key in previous:
                        decision[key] = previous[key]
        elif (decision['kind'] == 'upsert' and trigger == 'user_replied' and event_type == 'close'
                and decision['activity_at'] * 1000 <= seq and reason in _NATURAL_REASONS
                and decision['event_fields']['trigger_reason'] in ('session_followup', 'waiting_confirmation')):
            decision = {key: value for key, value in decision.items()
                        if key not in ('external_watches', 'completion_fact', 'progress_fact')}
            decision['kind'] = 'noop'
        yield decision
        if decision['kind'] not in ('excluded', 'close'):
            yield from decision.get('external_watches', ())
            if decision.get('completion_fact'):
                yield decision['completion_fact']
            elif decision.get('progress_fact'):
                yield decision['progress_fact']

    def _drain_commands(self):
        commands = list(self._deferred_commands)
        self._deferred_commands.clear()
        # Bound the drain to what is queued on entry; producers may keep adding.
        for _ in range(self._queue.qsize()):
            try:
                commands.append(self._queue.get_nowait())
            except queue.Empty:
                break

        roots = {}
        if any(command[0] in ('close', 'watch') for command in commands):
            # A worker/continuation can deliver a barrier for its root.
            try:
                roots = {sid: resolve_session_root(self.board, sid)
                         for sid in {command[1] for command in commands if command[0] != 'deploy'}}
            except Exception:
                # Only optimize ordering when alias membership is known.
                roots = None
        latest = defaultdict(dict)
        for index, (kind, sid, _, _) in enumerate(commands):
            root = roots.get(sid, sid) if roots is not None else sid
            if kind == 'evaluate':
                previous = latest[root].get(sid)
                if previous is not None:
                    commands[previous] = None
                latest[root][sid] = index
            elif kind == 'deploy' or roots is None:
                # Deployments can affect implicit sources and superseded batches.
                latest.clear()
            else:
                latest.pop(root, None)
        batch = deque(command for command in commands if command is not None)
        if self._retry_command is not None:
            batch.appendleft(self._retry_command)
        return batch

    def process_pending_events(self, *, now=None):
        result = Counter()
        with self._operations:
            config = self._load_config()
            self._enabled = config.enabled
            if not config.enabled:
                return {'enabled': False, 'processed': 0}
            if self._retry_command is None and not self._deferred_commands and self._queue.empty():
                return {'enabled': True, 'processed': 0}
            pending = self._pending(config)
            batch = self._drain_commands()
            hidden_deploys = None
            while batch:
                command = batch.popleft()
                current_time = time.time() if now is None else now
                self._retry_command = None
                try:
                    if command[0] == 'evaluate' and hidden_deploys is None:
                        hidden_deploys = _hidden_deploys(self.board)
                    if command[0] == 'deploy':
                        hidden_deploys = None
                    for decision in self._command_decisions(command, config, pending, current_time,
                                                            hidden_deploys=hidden_deploys):
                        checkpoint_action = self._apply_checkpoint(decision.get('checkpoint_candidate'), config, current_time)
                        if checkpoint_action != 'noop':
                            result['checkpoints_' + checkpoint_action] += 1
                        self._remember_checkpoint_status(decision)
                        result[self._apply(decision, config, pending, current_time, command[2])] += 1
                    result['processed'] += 1
                except (sqlite3.Error, OSError):
                    self._retry_command = command
                    self._deferred_commands = batch
                    result['errors'] += 1
                    break
                except Exception:
                    # Malformed local metadata should not block subsequent commands.
                    result['errors'] += 1
            return {'enabled': True, 'processed': 0, **result}

    def _delivery_result(self, config, token, batch):
        try:
            result = self._post(config.endpoint, token, config.node,
                                [item['event'] for item in batch], timeout=self._http_timeout)
            if result.ok:
                results = result.results_by_id
                if len(results) == len(batch) and all(
                    (entry := results.get(item['event_id'], {})).get('canonical_key') == item['canonical_key']
                    and outcome_matches_event_type(item['event_type'], entry.get('outcome'))
                    for item in batch
                ):
                    accepted = result.accepted if type(result.accepted) is int else 0
                    return results, min(len(batch), max(0, accepted)), None
            return None, 0, 'delivery_retry' if result.retryable else 'delivery_protocol_error'
        except Exception:
            return None, 0, 'delivery_retry'

    def flush_once(self, *, now=None, max_batches=20):
        stats = {**dict.fromkeys(COUNTERS, 0), 'batches': 0, 'backoff': 0,
                 'checkpoint_delivery': {}, 'checkpoint_pending': 0, 'checkpoint_backoff': 0}
        with self._operations:
            config = self._load_config()
            self._enabled = config.enabled
            if not config.enabled:
                return dict(stats, enabled=False)
            token = None
            pending = None
            for _ in range(max_batches):
                current_time = time.time() if now is None else now
                batch = self.store.claim_due_batch(current_time, source_node=config.node)
                if not batch:
                    break
                if token is None:
                    token, _ = load_ingest_token(config.token_path)
                    if not token:
                        self._enabled = False
                        return dict(stats, enabled=False)
                safe = []
                for item in batch:
                    # Recheck older durable entries before a retry can expose newly excluded data.
                    ctx = extract_session_context(self.board, item['event']['session_id'],
                                                  blacklist=config.privacy_blacklist, metadata_only=True)
                    if item['trigger_reason'] == 'l4_or_excluded':
                        if ctx.get('exists') and not ctx['exclusion_reasons']:
                            self.store.drop_outbox_item(item['store_key'], item['event_id'])
                            if pending is not None:
                                pending.pop(item['store_key'], None)
                            continue
                        safe.append(item)
                        continue
                    if not ctx['exclusion_reasons']:
                        safe.append(item)
                        continue
                    if pending is None:
                        pending = self._pending(config)
                    self._apply(dict(ctx, kind='excluded'), config, pending, current_time, current_time)
                if not safe:
                    continue
                results, accepted, error = self._delivery_result(config, token, safe)
                finished_at = time.time() if now is None else now
                stats['batches'] += 1
                if error:
                    stats['backoff'] += self.store.mark_batch_retry(safe, error, now=finished_at,
                                                                   base_delay=self._backoff_base,
                                                                   max_delay=self._backoff_cap)
                    break
                counts = self.store.ack_batch_results(safe, results, now=finished_at)
                pending = None
                for outcome in OUTCOMES:
                    stats['facts_saved' if outcome == 'fact_saved' else outcome] += counts[outcome]
                stats['accepted'] += accepted
                if self._stop.is_set() or not self._queue.empty():
                    break
            stored = self.store.get_stats()
            checkpoints = self.flush_checkpoints_once(now=now, max_batches=max_batches)
            return dict(stats, enabled=True, pending=stored['pending'], pushed_active=stored['pushed_active'],
                        checkpoint_delivery=checkpoints, checkpoint_pending=checkpoints.get('pending', 0),
                        checkpoint_backoff=checkpoints.get('backoff', 0))

    def flush_checkpoints_once(self, *, now=None, max_batches=20):
        stats = {'batches': 0, 'accepted': 0, 'backoff': 0, 'dropped': 0, 'restricted': 0}
        with self._operations:
            config = self._load_config()
            if not config.enabled or not config.checkpoints_url:
                return dict(stats, enabled=False, pending=0)
            token = None
            for _ in range(max_batches):
                current_time = time.time() if now is None else now
                batch = self.store.claim_due_checkpoint_batch(current_time, source_node=config.node)
                if not batch:
                    break
                if token is None:
                    token, _ = load_ingest_token(config.token_path)
                    if not token:
                        return dict(stats, enabled=False, pending=self.store.get_checkpoint_stats()['pending'])
                safe = []
                for item in batch:
                    sid, payload = item['session_id'], item['checkpoint']
                    ctx = extract_session_context(self.board, sid, blacklist=config.privacy_blacklist, metadata_only=True)
                    payload_l4, payload_secret, integrity_ok = checkpoint_has_sensitive_content(payload)
                    cur_l4 = bool(ctx.get('is_l4') or payload_l4)
                    cur_priv = bool(ctx.get('privacy_blocked') or payload_secret or payload.get('privacy_blocked'))
                    if cur_l4 or cur_priv:
                        if not (is_restricted_checkpoint_header(payload) and payload['is_l4'] == cur_l4
                                and payload['privacy_blocked'] == cur_priv):
                            version = self.store.next_checkpoint_version(config.node, sid, now=current_time)
                            cp = build_restricted_checkpoint(node=config.node, session_id=sid,
                                checkpoint_version=version, updated_at=max(1, int(current_time)),
                                is_l4=cur_l4, privacy_blocked=cur_priv)
                            fingerprint = compute_checkpoint_fingerprint(cp)
                            self.store.enqueue_checkpoint(cp, fingerprint=fingerprint, now=current_time)
                            item = dict(item, checkpoint=cp, checkpoint_version=version,
                                        fingerprint=fingerprint, is_restricted=1)
                            stats['restricted'] += 1
                    elif ctx.get('is_self_meta') or not integrity_ok:
                        stats['dropped'] += self.store.drop_checkpoint_outbox_item(config.node, sid, item['checkpoint_version'])
                        continue
                    safe.append(item)
                if not safe:
                    continue
                error, result = None, None
                try:
                    build_checkpoints_payload(config.node, [item['checkpoint'] for item in safe])
                    result = self._checkpoint_post(config.checkpoints_url, token, config.node,
                                                   [item['checkpoint'] for item in safe], timeout=self._http_timeout)
                    results = result.results_by_key
                    expected = {(item['node'], item['session_id']) for item in safe}
                    if not (result.ok and set(results) == expected and all(
                        isinstance(entry := results[(item['node'], item['session_id'])], dict)
                        and entry.get('node') == item['node'] and entry.get('session_id') == item['session_id']
                        and type(entry.get('checkpoint_version')) is int
                        and entry['checkpoint_version'] == item['checkpoint_version']
                        and entry.get('outcome') in CHECKPOINT_OUTCOMES for item in safe
                    )):
                        error = 'checkpoint_delivery_retry' if result.retryable else 'checkpoint_delivery_protocol_error'
                except Exception:
                    error = 'checkpoint_delivery_retry'
                finished_at = time.time() if now is None else now
                stats['batches'] += 1
                if error:
                    stats['backoff'] += self.store.mark_checkpoint_batch_retry(safe, error, now=finished_at,
                        base_delay=self._backoff_base, max_delay=self._backoff_cap)
                    break
                counts = self.store.ack_checkpoint_batch_results(safe, results, now=finished_at)
                stats['accepted'] += sum(counts[outcome] for outcome in CHECKPOINT_SUCCESS_OUTCOMES)
                for outcome in CHECKPOINT_OUTCOMES:
                    stats[outcome] = stats.get(outcome, 0) + counts[outcome]
                if self._stop.is_set() or not self._queue.empty():
                    break
            return dict(stats, enabled=True, pending=self.store.get_checkpoint_stats()['pending'])

    def _reconcile_decision(self, decision, config, pending, *, recent, now=None, natural_decision=None):
        if decision['kind'] in ('excluded', 'close'):
            return decision
        if decision['kind'] == 'upsert':
            return decision if recent else None
        if decision['kind'] != 'noop':
            return None
        sid = decision['session_id']
        trigger, event_type, seq = self._current(sid, config, pending)
        if event_type != 'upsert':
            return None
        if trigger == 'async_watch':
            reason = 'watch_completed'
        elif trigger in ('deploy_blocked', 'deploy_in_progress'):
            reason = decision.get('deploy_terminal') or 'deploy_settled'
        else:
            if (trigger == 'session_followup' and recent and not decision.get('hidden')
                    and decision.get('activity_at', 0) * 1000 <= seq):
                current = natural_decision if natural_decision is not None else self._decision(sid, config, natural=True, now=now)
                if current['kind'] == 'upsert':
                    return None
            reason = 'user_replied'
        return dict(self._explicit_close(sid, config, reason), reconciled=True)

    def reconcile_recent_sessions(self, *, days=14, flush=True, dry_run=False, now=None):
        now = time.time() if now is None else now
        with self._operations:
            config = self._load_config()
            self._enabled = config.enabled
            totals = Counter()
            checkpoint_totals = Counter()
            report = {'enabled': config.enabled, 'days': days, 'dry_run': dry_run, 'scanned': 0, 'checkpoints': {}}
            if not config.enabled:
                return dict(report, disabled_reason=config.disabled_reason)
            if not dry_run:
                self.process_pending_events(now=now)
            has_db = not dry_run or db_exists(self.store.data_dir)
            pending = self._pending(config) if has_db else {}
            recent = {row['session_id'] for row in list_recent_unarchived_sessions(self.board, days=days, now=now)}
            active = self.store.list_pushed_active(node=config.node) if has_db else []
            fact_sessions = self.store.list_pushed_fact_session_ids(node=config.node) if has_db else []
            targets = dict.fromkeys([*sorted(recent), *fact_sessions, *(row['session_id'] for row in active),
                                     *(item['event']['session_id'] for item in pending.values())])
            hidden_deploys = _hidden_deploys(self.board)
            for sid in targets:
                raw_decision = self._decision(sid, config, now=now, hidden_deploys=hidden_deploys)
                if sid in recent and raw_decision['kind'] != 'excluded':
                    session_key = canonical_key_for(config.node, sid)
                    for key, item in list(pending.items()):
                        if (item['trigger_reason'] == 'l4_or_excluded'
                                and (key == session_key or (is_watch_canonical_key(key)
                                     and item['event']['session_id'] == sid and item['node'] == config.node))):
                            pending.pop(key, None)
                            if dry_run or self.store.drop_outbox_item(key, item['event_id']):
                                totals['dropped'] += 1
                natural = None
                if sid in recent:
                    if raw_decision['kind'] == 'excluded' and (raw_decision.get('is_l4') or raw_decision.get('privacy_blocked')):
                        candidate = dict(restricted=True, session_id=raw_decision['session_id'],
                            is_l4=bool(raw_decision.get('is_l4')), privacy_blocked=bool(raw_decision.get('privacy_blocked')),
                            exists=bool(raw_decision.get('exists')))
                    elif raw_decision['kind'] not in ('excluded', 'close'):
                        natural = self._decision(sid, config, natural=True, live_fact=True, include_checkpoint=True,
                                                 now=now, hidden_deploys=hidden_deploys)
                        candidate = natural.get('checkpoint_candidate')
                    else:
                        candidate = None
                    checkpoint_totals[self._apply_checkpoint(candidate, config, now, dry_run=dry_run)] += 1
                    if not dry_run:
                        self._remember_checkpoint_status(natural or raw_decision)
                    if natural is not None and natural['kind'] == 'excluded':
                        raw_decision = natural
                decision = self._reconcile_decision(raw_decision, config, pending, recent=sid in recent, now=now,
                                                    natural_decision=natural)
                if decision is not None:
                    totals[self._apply(decision, config, pending, now, now, dry_run=dry_run)] += 1
                if natural is not None:
                    if natural['kind'] not in ('excluded', 'close'):
                        exits = list(natural.get('external_watches', ()))
                        if natural.get('completion_fact'):
                            exits.append(natural['completion_fact'])
                        elif natural.get('progress_fact'):
                            exits.append(natural['progress_fact'])
                        for extra in exits:
                            totals[self._apply(extra, config, pending, now, now, dry_run=dry_run)] += 1
            report['checkpoints'] = dict(checkpoint_totals)
            report.update(scanned=len(targets), **{key: totals[key] for key in
                                                  ('upsert', 'close', 'dropped', 'duplicate', 'noop', 'fact')})
            if flush and not dry_run:
                report['delivery'] = self.flush_once(now=now)
            if not dry_run:
                self._wake.set()
            return report
