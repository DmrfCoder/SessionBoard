"""Project Tower's authoritative session state into a single personal Todo."""

from contextlib import nullcontext
from datetime import datetime, timezone
from math import isfinite
import os
import sqlite3
from types import SimpleNamespace
import time

import cli_continuations

from tatai.core import goal_ledger, schedule_store, teams
from tatai.core.followup_state import single_model_task_view
from tatai.core.transcripts import read_transcript

from .filters import (
    classify_completion_fact, classify_external_watches, classify_natural_followup,
    classify_progress_fact, evaluate_exclusion, is_bridge_workspace_session,
    detect_l4_in_text, has_hardcoded_secret_marker, _scrub_completion_text,
)
from .checkpoint import sample_git_context, MAX_ROLLING_SUMMARY_LEN, MAX_EXTERNAL_RECEIPTS
from .config import validate_http_url
from .schema import build_source_url, extract_entity_anchors, extract_mr_urls, extract_settings_deploy_urls, extract_uggt_urls

_HUMAN_CHECKPOINT_KINDS = frozenset({
    'design_confirm', 'stage_confirm', 'human_confirm', 'manual_confirm', 'user_confirm',
})
_QUESTION_CACHE_TTL = 2.0
_WAIT_FIELDS = ('pending_questions', 'desktop_awaiting_question', 'needs_input', 'awaiting_question',
                'needs_approval', 'pending_approvals')
_SESSION_TIME_FIELDS = ('completed_at', 'last_activity_at', 'updated_at', 'turn_started_at',
                        'prompt_at', 'created_at')

_CLOSE_TEXT = {
    'user_replied': '用户已回复或处理确认',
    'user_abandoned': '用户已停止或放弃会话',
    'session_archived': '会话已归档或删除',
    'deploy_settled': '发布已完成或已解除阻塞',
    'superseded': '同项目同分支的后续发布已完成',
    'watch_completed': '会话已无活跃守望',
}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value if isinstance(value, str) else ''


def _positive_timestamp(*values):
    for value in values:
        if isinstance(value, str):
            try:
                stamp = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
                value = (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
        if type(value) is int and value > 0:
            return value
        if type(value) is float and isfinite(value) and value > 0:
            return value
    return None


def resolve_session_root(board, session_id):
    data_dir = getattr(getattr(board, 'worktree_store', None), 'data_dir', None)
    current = session_id
    seen = set()
    while current and current not in seen:
        seen.add(current)
        parent = (cli_continuations.root_for_child(current)
                  or teams.root_for_worker_session(current, data_dir=data_dir))
        if not parent or parent == current:
            return current
        current = parent
    return session_id


def _visible(board, row, continuations, workers, deploys):
    from tatai.core.session_search import is_visible_session

    if row.get('is_repo_integrator'):
        return False
    return bool(is_visible_session(board, row, continuations, workers, deploys))


def _hidden_deploys(board):
    from tatai.core import events, worktree_integrator
    from tatai.web.handlers import worktree

    store = getattr(board, 'worktree_store', None)
    if store is None:
        return set()
    snapshot = events._worktree_snapshot(board, store)
    if snapshot is None:
        list_integrators = getattr(store, 'list_repo_integrators', None)
        rows = list_integrators() if callable(list_integrators) else worktree.worktree_store(board).list_repo_integrators()
        deployments = worktree.deployment_records(board)
    else:
        rows = snapshot['repo_integrators']
        deployments, _ = events._worktree_record_maps(board, snapshot)
    return worktree.hidden_deploy_session_ids(
        board, records=deployments, integrator_children=worktree_integrator.hidden_session_ids(board, rows=rows),
    )


def list_recent_unarchived_sessions(board, *, days=14, now=None):
    from tatai.core.board import board_archived

    now = time.time() if now is None else now
    since = now - days * 86400
    with getattr(board, 'lock', nullcontext()):
        sessions = {sid: dict(row, session_id=sid) for sid, row in board.sessions.items() if isinstance(row, dict)}
        archives = dict(getattr(board, 'archived_sessions', {}))
        rollout_paths = dict(getattr(board, 'rollout_paths', {}))
    snapshot = SimpleNamespace(sessions=sessions, rollout_paths=rollout_paths)
    data_dir = getattr(getattr(board, 'worktree_store', None), 'data_dir', None)
    continuations = cli_continuations.all_child_ids()
    workers = teams.all_hidden_worker_session_ids(data_dir=data_dir)
    deploys = _hidden_deploys(board)
    visible = []
    for sid, row in sessions.items():
        if not _visible(snapshot, row, continuations, workers, deploys):
            continue
        _, view = single_model_task_view(snapshot, row)
        if max((_positive_timestamp(view.get(key)) or 0) for key in ('last_activity_at', 'updated_at')) < since:
            continue
        if not board_archived(view, archives.get(sid)):
            visible.append(view)
    return visible


def _record_batches(record):
    return [
        batch for batch in (_mapping(_mapping(record).get('meta')).get('batches') or ())
        if isinstance(batch, dict) and batch.get('kind') != 'troubleshoot'
    ]


def _explicit_sources(batch):
    return [
        source['session_id'] for source in (batch.get('sources') or ())
        if isinstance(source, dict) and _text(source.get('session_id'))
        and not source.get('implicit') and _mapping(source.get('request')).get('source') != 'implicit'
    ]


def _install_waiting(batch):
    return _mapping(batch.get('deferred_install')).get('status') == 'waiting'


def _dismissed(batch):
    return batch.get('state') == 'dismissed' or bool(batch.get('dismissed'))


def find_superseded_blocked_sessions(worktree_store, repo_root, target_branch, *,
                                      settled_batch_id=None, exclude_session_ids=()):
    if worktree_store is None or not repo_root or not target_branch:
        return []
    history = [batch for batch in _record_batches(worktree_store.get_repo_integrator(repo_root))
               if batch.get('target_branch') == target_branch]
    settled_index = next((
        i for i in reversed(range(len(history))) if history[i].get('state') == 'settled'
        and (settled_batch_id is None or history[i].get('batch_id') == settled_batch_id)
    ), None)
    if settled_index is None:
        return []
    candidates = []
    # A later batch for the same source can represent a fresh pending episode.
    newer_sources = {sid for batch in history[settled_index + 1:] for sid in _explicit_sources(batch)}
    for batch in history[:settled_index]:
        if batch.get('state') == 'blocked' and not _dismissed(batch) and not _install_waiting(batch):
            candidates.extend(_explicit_sources(batch))
    excluded = set(exclude_session_ids) | newer_sources
    return list(dict.fromkeys(sid for sid in candidates if sid and sid not in excluded))


def _metadata_context(board, session_id, snapshot=None):
    from tatai.core.board import board_archived

    sid = resolve_session_root(board, session_id)
    store = getattr(board, 'worktree_store', None)
    data_dir = getattr(store, 'data_dir', None)
    saved_team = _mapping(_mapping(
        teams.get_team_session(sid, data_dir=data_dir, allow_migration=False)
    ).get('state'))
    target = teams.resolve_single_model_target(sid, data_dir=data_dir) or sid
    with getattr(board, 'lock', nullcontext()):
        sessions = board.sessions
        raw = sessions.get(sid)
        root_row = dict(raw, session_id=sid) if isinstance(raw, dict) else {}
        archived_at = getattr(board, 'archived_sessions', {}).get(sid)
        team = _mapping(root_row.get('team')) or saved_team
        aliases = tuple(dict.fromkeys(key for key in (sid, session_id, target, team.get('active_worker_sid')) if key))
        topics = getattr(board, 'session_topics', {})
        followups = getattr(board, 'followups', {})
        source_rows = {key: dict(_mapping(sessions.get(key)), session_id=key,
                                  topic_meta=dict(_mapping(topics.get(key)))) for key in aliases}
        title = getattr(board, 'custom_titles', {}).get(sid)
        source_followups = {key: dict(_mapping(followups.get(key))) for key in aliases}
        _, view = single_model_task_view(board, root_row, single_targets={sid: target}) if root_row else (sid, {})
    row = {**root_row, **view, 'session_id': sid}
    row['topic_meta'] = source_rows[sid]['topic_meta']
    for field in ('source_kind', 'topic_id', 'topic_key', 'topic_title', 'group_name', 'summary_one_liner'):
        if row['topic_meta'].get(field):
            row[field] = row['topic_meta'][field]
    row['title'] = title or row.get('custom_title') or row.get('title') or row.get('auto_title')
    worktree = dict(_mapping(row.get('worktree')))
    if store is not None:
        records = None if snapshot is None else snapshot['worktrees']
        record = (store.get_worktree(sid) if records is None else
                  next((record for record in records if record['session_id'] == sid), None))
        if not record:
            record = next((record for record in (store.list_worktrees() if records is None else records)
                           if _mapping(record.get('meta')).get('bound_session_id') == sid
                           or (row.get('cwd') and record.get('worktree_path') == row['cwd'])), None)
        worktree.update(_mapping(record))
    row['worktree'] = worktree
    repo_root = worktree.get('repo_root') or row.get('repo_root')
    row['repo_root'] = repo_root
    row['project_root'] = repo_root or row.get('project_root') or row.get('cwd')
    if isinstance(row['project_root'], str) and (
        not row.get('project_name') or row['project_name'] == os.path.basename(_text(row.get('cwd')).rstrip('/'))
    ):
        row['project_name'] = os.path.basename(row['project_root'].rstrip('/'))
    row.update(exists=bool(root_row), archived=board_archived(view, archived_at),
               source_rows=source_rows, source_followups=source_followups, team=team)
    return row


def _exclusion(ctx, blacklist):
    decisions = [evaluate_exclusion(row, blacklist=blacklist)
                 for row in (ctx, *ctx['source_rows'].values())]
    return {
        'is_l4': any(decision.is_l4 for decision in decisions),
        'is_self_meta': any(decision.is_self_meta for decision in decisions),
        'privacy_blocked': any(decision.privacy_blocked for decision in decisions),
        'exclusion_reasons': tuple(dict.fromkeys(reason for decision in decisions for reason in decision.reasons)),
    }


def _pending_signals(value):
    if type(value) is bool or type(value) is int:
        return (True,) if value > 0 else ()
    if isinstance(value, dict):
        if 'pending' in value:
            if value['pending'] is True:
                return (value,)
            return _pending_signals(value['pending'])
        value = (value,)
    if not isinstance(value, (list, tuple)):
        return ()
    terminal_states = ('answered', 'resolved', 'approved', 'denied', 'expired', 'closed', 'canceled',
                       'cancelled', 'completed', 'superseded')
    return tuple(signal for signal in value if isinstance(signal, dict) and signal
                 and not signal.get('answered') and not signal.get('resolved')
                 and signal.get('state', signal.get('status')) not in terminal_states)


def _signal_timestamp(signal, fields):
    row = _mapping(signal)
    return _positive_timestamp(*(row.get(field) for field in fields))


def _waiting_confirmation_info(board, ctx, *, monotonic_now=None):
    monotonic_now = time.monotonic() if monotonic_now is None else monotonic_now
    ids = ctx['related_ids']
    rows = (ctx, *ctx['source_rows'].values())
    question_fields = ('created_at', 'timestamp', 'submitted_at', 'updated_at')
    stamps = []

    def observe(signals, fields):
        for signal in _pending_signals(signals):
            row = _mapping(signal)
            stamp = _signal_timestamp(row, fields)
            if stamp is None:
                stamp = max((_signal_timestamp(question, fields) or 0
                             for question in _pending_signals(row.get('questions'))), default=0)
            stamps.append(stamp or 0)

    for row in rows:
        for field in _WAIT_FIELDS:
            observe(row.get(field), question_fields)
        if row.get('awaiting') in ('question', 'approval'):
            stamps.append(0)

    followups = ctx['source_followups']
    for item in followups.values():
        if item.get('status') not in ('failed', 'canceled', 'cancelled', 'stopped'):
            confirmation = item.get('confirmation_pending')
            if confirmation is True:
                stamps.append(_signal_timestamp(item, ('created_at', 'submitted_at', 'updated_at')) or 0)
            elif isinstance(confirmation, dict):
                observe(confirmation, ('created_at', 'submitted_at', 'updated_at'))
        pending = getattr(item.get('bridge'), 'pending_questions', None)
        if callable(pending):
            observe(pending(), question_fields)

    team = ctx['team']
    checkpoint = _mapping(team.get('checkpoint'))
    if (team.get('status') in (None, '', 'paused_checkpoint') and not team.get('company_only')
            and checkpoint.get('kind') in _HUMAN_CHECKPOINT_KINDS and not checkpoint.get('company_only')):
        observe(checkpoint, ('created_at', 'paused_at', 'updated_at'))

    approvals = getattr(getattr(board, 'approvals', None), 'pending', None)
    if callable(approvals):
        for sid in ids:
            observe([ticket for ticket in _pending_signals(approvals(sid))
                     if _mapping(ticket).get('state') == 'pending'], ('created_at', 'updated_at'))

    for name in ('claude_waits', 'antigravity_waits'):
        pending = getattr(getattr(board, name, None), 'pending', None)
        if callable(pending):
            for sid in ids:
                observe(pending(sid, 'question'), ('created_at', 'submitted_at', 'updated_at'))

    cache = _mapping(getattr(getattr(board, 'questions', None), 'cache', None))
    for sid in ids:
        entry = cache.get(sid)
        if (isinstance(entry, tuple) and len(entry) >= 2 and type(entry[0]) in (int, float)
                and 0 <= monotonic_now - entry[0] < _QUESTION_CACHE_TTL):
            observe(_mapping(entry[1]).get('pending'), question_fields)

    return bool(stamps), max(stamps, default=0) or None


def _enrich_context(board, ctx, snapshot=None, *, now=None):
    now = time.time() if now is None else now
    sid = ctx['session_id']
    store = getattr(board, 'worktree_store', None)
    ids = set(ctx['source_rows'])
    ids.update(i for row in (ctx, *ctx['source_rows'].values())
               if isinstance(i := row.get('native_session_id'), str) and i)
    ctx['related_ids'] = ids
    ctx['waiting_confirmation'], ctx['confirmation_at'] = _waiting_confirmation_info(board, ctx)

    ctx['active_watches'] = []
    for watch in schedule_store.list_active_watches():
        if not isinstance(watch, dict):
            continue
        expires_at = _positive_timestamp(watch.get('expires_at'))
        if (watch.get('status') != 'active' or watch.get('enabled', 1) == 0
                or (expires_at is not None and expires_at <= now)):
            continue
        target = _mapping(watch.get('target_config'))
        escalation = _mapping(_mapping(target.get('escalate_target')).get('target_config'))
        origin_ids = (watch.get('created_by_session_id'), target.get('session_id'), escalation.get('session_id'))
        if any(cid and (cid in ids or resolve_session_root(board, cid) == sid) for cid in origin_ids):
            ctx['active_watches'].append(watch)

    integrator = {}
    if store is not None:
        integrators = None if snapshot is None else snapshot['repo_integrators']
        repo_root = ctx['repo_root']
        if repo_root:
            if integrators is None:
                integrator = _mapping(store.get_repo_integrator(repo_root))
            else:
                integrator = next((row for row in integrators if row['repo_root'] == str(repo_root)), {})
        else:
            rows = store.list_repo_integrators() if integrators is None else integrators
            for record in rows:
                if any(ids.intersection(_explicit_sources(batch)) for batch in _record_batches(record)):
                    integrator = record
                    break
    ctx.update(integrator_status=integrator.get('status'),
               integrator_active_batch_id=integrator.get('active_batch_id'),
               integrator_last_deployed_commit=integrator.get('last_deployed_commit'),
               batch_history=_record_batches(integrator))


def _read_transcript_snapshot(board, ctx, *, max_recent_users=20, max_recent_turns=10):
    if _read_recent_messages is not _ORIGINAL_READ_RECENT_MESSAGES:
        recent = tuple(_read_recent_messages(board, ctx, max_recent_users=max_recent_users))
        if len(recent) == 4:
            recent += ((recent[1],) if recent[1] else (),)
        assistant, user, last_ts, assistant_ts, recent_users = recent
        turns = [{'role': role, 'text': text} for role, text in
                 (('user', user), ('assistant', assistant)) if text]
        scanned = tuple(dict.fromkeys([assistant, user, *(turn['text'] for turn in turns), *recent_users]))
        return (*recent, turns, scanned)
    try:
        transcript = read_transcript(board, ctx['session_id'], copy_result=False)
        texts, recent_users, reverse_turns = {}, [], []
        first_message = True
        last_msg_ts = assistant_msg_ts = None
        for message in reversed(transcript.get('messages', ())):
            if not isinstance(message, dict) or message.get('synthetic'):
                continue
            role = message.get('role')
            if role not in ('assistant', 'user'):
                continue
            stamp = _positive_timestamp(message.get('timestamp'))
            if first_message:
                last_msg_ts, first_message = stamp, False
            text = message.get('text')
            if not isinstance(text, str):
                continue
            if role not in texts:
                texts[role] = text
                if role == 'assistant':
                    assistant_msg_ts = stamp
            if role == 'user' and len(recent_users) < max_recent_users:
                recent_users.append(text)
            if len(reverse_turns) < max_recent_turns:
                reverse_turns.append({'role': role, 'text': text})
            if len(texts) == 2 and len(recent_users) >= max_recent_users and len(reverse_turns) >= max_recent_turns:
                break
        turns = list(reversed(reverse_turns))
        assistant, user = texts.get('assistant', ''), texts.get('user', '')
        scanned = tuple(dict.fromkeys([assistant, user, *(turn['text'] for turn in turns), *recent_users]))
        return assistant, user, last_msg_ts, assistant_msg_ts, tuple(recent_users), turns, scanned
    except Exception:
        return '', '', None, None, (), [], ()


def _read_recent_messages(board, ctx, *, max_recent_users=20):
    return _read_transcript_snapshot(board, ctx, max_recent_users=max_recent_users)[:5]


_ORIGINAL_READ_RECENT_MESSAGES = _read_recent_messages


def _read_last_messages(board, ctx):
    return _read_recent_messages(board, ctx)[:4]


def extract_session_context(board, session_id, *, include_transcript=False, blacklist=None,
                            metadata_only=False, now=None):
    from tatai.core import events

    store = getattr(board, 'worktree_store', None)
    snapshot = events._worktree_snapshot(board, store) if store is not None else None
    ctx = _metadata_context(board, session_id, snapshot)
    ctx.update(_exclusion(ctx, blacklist))
    if ctx['exclusion_reasons']:
        return {key: ctx[key] for key in ('session_id', 'is_l4', 'is_self_meta', 'privacy_blocked', 'exclusion_reasons', 'exists')}
    if metadata_only or not ctx['exists'] or ctx['archived']:
        return ctx
    _enrich_context(board, ctx, snapshot, now=now)
    if include_transcript and _visible(board, ctx, set(), set(), _hidden_deploys(board)):
        ctx['assistant_text'], ctx['user_text'], ctx['last_msg_ts'], ctx['assistant_msg_ts'] = _read_last_messages(board, ctx)
    return ctx


def _deployment(ctx):
    """Project the latest explicit source batch, including terminal history for reconciliation."""
    history = ctx['batch_history']
    ids = ctx['related_ids']
    linked = [(i, batch) for i, batch in enumerate(history) if ids.intersection(_explicit_sources(batch))]
    if not linked:
        return None, None, None

    index, batch = linked[-1]
    state, branch = batch.get('state'), batch.get('target_branch')
    status = ctx.get('integrator_status')
    settled = (None, 'deploy_settled', None)
    if _dismissed(batch) or state == 'settled':
        return settled
    newer = [item for item in history[index + 1:] if not branch or item.get('target_branch') == branch]
    for item in reversed(newer):
        if item.get('state') == 'settled':
            return None, 'superseded', None
        if _dismissed(item):
            return settled

    batch_id = batch.get('batch_id')
    if state in ('queued', 'started'):
        if not batch_id or batch_id != ctx.get('integrator_active_batch_id') or status not in (None, '', 'deploying'):
            return settled
        return 'deploy_in_progress', None, batch
    if state == 'blocked' and _install_waiting(batch):
        return settled if status == 'idle' or newer else ('deploy_in_progress', None, batch)
    if state == 'blocked' and batch_id:
        deployed = ctx.get('integrator_last_deployed_commit')
        if status == 'idle' and (not branch or deployed and deployed == batch.get('target_commit')):
            return settled
        return 'deploy_blocked', None, batch
    return None, None, None


def _watch_timestamp(watches):
    latest = max(
        (_positive_timestamp(value) or 0)
        for watch in watches
        for value in (watch.get('last_run_at'), _mapping(watch.get('watch_meta')).get('handoff_at'),
                      watch.get('created_at'))
    )
    return latest or max(_positive_timestamp(watch.get('updated_at')) or 0 for watch in watches) or None


def _upsert_decision(decision, occurred_at, fields):
    if occurred_at is None or int(occurred_at) < 1:
        return dict(decision, kind='noop', missing_occurred_at=True)
    return dict(decision, kind='upsert', event_occurred_at=int(occurred_at), event_fields=fields)


def _event_metadata(ctx, *texts):
    topic_id = _text(ctx.get('topic_id') or ctx.get('topic_key')).strip()
    texts = (*texts, _text(ctx.get('title')), _text(ctx.get('summary_one_liner')))
    fields = {'title': _text(ctx.get('title')), 'project_name': _text(ctx.get('project_name'))}
    if topic_id and all(ch.isprintable() for ch in topic_id):
        fields['topic_id'] = topic_id
    if anchors := extract_entity_anchors(*texts, topic_id=fields.get('topic_id')):
        fields['entity_anchors'] = anchors
    if urls := extract_mr_urls(*texts):
        fields['mr_urls'] = list(dict.fromkeys(url.split('#', 1)[0].split('?', 1)[0] for url in urls))
    if urls := extract_settings_deploy_urls(*texts):
        fields['settings_deploy_urls'] = urls
    if urls := extract_uggt_urls(*texts):
        fields['uggt_urls'] = urls
    return fields


def _merge_exit_metadata(metadata, fields):
    result = {**metadata, **fields}
    for name in ('entity_anchors', 'mr_urls', 'settings_deploy_urls', 'uggt_urls', 'artifacts'):
        values = list(dict.fromkeys([*fields.get(name, ()), *metadata.get(name, ())]))
        if values:
            result[name] = values
        else:
            result.pop(name, None)
    return result


def _session_status(ctx, *, waiting, deployment, team):
    if waiting or deployment == 'deploy_blocked':
        return 'waiting_confirmation'
    if deployment == 'deploy_in_progress' or ctx['active_watches']:
        return 'watching'
    if ctx.get('status') == 'running' or ctx.get('status_pending') or team.get('status') == 'running':
        return 'running'
    if ctx.get('status') == 'completed':
        return 'completed'
    return 'idle'


_ACTIVE_LOCAL_STATES = frozenset({'queued', 'pending', 'running', 'starting', 'in_progress', 'streaming', 'submitting'})


def _checkpoint_runtime_state(ctx, *, waiting=False, deployment=None, team=None,
                              assistant_msg_ts=None, last_msg_ts=None):
    team = _mapping(ctx.get('team')) if team is None else team
    rows = (ctx, *_mapping(ctx.get('source_rows')).values())
    followups = _mapping(ctx.get('source_followups')).values()
    local_active = any(row.get('status') in _ACTIVE_LOCAL_STATES for row in followups)
    running = (any(row.get('status') == 'running' or bool(row.get('status_pending'))
                   or any(row.get(key) for key in ('active_subagents', 'running_subagents', 'running_tools', 'active_tools'))
                   for row in rows)
               or team.get('status') in ('running', 'dispatching', 'merging', 'verifying') or local_active)
    pending = (bool(waiting) or deployment in ('deploy_in_progress', 'deploy_blocked')
               or _mapping(ctx.get('worktree')).get('status') in ('creating', 'merging') or local_active)
    status = ('running' if running else 'waiting_confirmation' if waiting else 'paused'
              if ctx.get('status') == 'paused' or team.get('status') in ('paused', 'paused_checkpoint')
              else 'completed' if ctx.get('status') == 'completed' else 'idle')
    quiescent = not running and not bool(ctx.get('archived')) and ctx.get('status') != 'running'
    settled = int(_positive_timestamp(assistant_msg_ts, last_msg_ts, ctx.get('completed_at'),
                                     ctx.get('last_activity_at'), ctx.get('updated_at')) or 0) if quiescent else 0
    return {'checkpoint_status': status, 'quiescent': quiescent,
            'has_pending_local_ops': bool(pending), 'turn_settled_at': settled}


def _checkpoint_texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _checkpoint_texts(key)
            yield from _checkpoint_texts(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _checkpoint_texts(child)


def close_fields(reason):
    return {'trigger_reason': reason, 'close_reason': _CLOSE_TEXT[reason]}


def evaluate_session_todo(board, session_id, *, config, allow_natural_followup=False,
                          allow_progress_fact=False, model_classifier=None, now=None, hidden_deploys=None,
                          include_checkpoint=False, left_running=False, git_sampler=None):
    ctx = extract_session_context(board, session_id, blacklist=config.privacy_blacklist, now=now)
    decision = {key: ctx[key] for key in ('session_id', 'is_l4', 'is_self_meta', 'exclusion_reasons')}
    decision.update(privacy_blocked=bool(ctx.get('privacy_blocked')), exists=bool(ctx.get('exists')),
                    checkpoint_status='excluded' if ctx['exclusion_reasons'] else 'archived')
    if ctx['exclusion_reasons']:
        if include_checkpoint and (ctx['is_l4'] or ctx.get('privacy_blocked')):
            decision['checkpoint_candidate'] = dict(restricted=True, session_id=ctx['session_id'],
                is_l4=bool(ctx['is_l4']), privacy_blocked=bool(ctx.get('privacy_blocked')), exists=bool(ctx.get('exists')))
        return dict(decision, kind='excluded')
    decision['activity_at'] = max((_positive_timestamp(ctx.get(key)) or 0)
                                  for key in ('prompt_at', 'turn_started_at'))
    if not ctx['exists'] or ctx['archived']:
        return dict(decision, kind='close', event_fields=close_fields('session_archived'))
    sid = ctx['session_id']
    deployment, deploy_terminal, batch = _deployment(ctx)
    runtime = _checkpoint_runtime_state(ctx, waiting=ctx['waiting_confirmation'], deployment=deployment)
    decision['checkpoint_status'] = runtime['checkpoint_status']
    if hidden_deploys is None:
        hidden_deploys = _hidden_deploys(board)
    if not _visible(board, ctx, set(), set(), hidden_deploys):
        return dict(decision, kind='noop', hidden=True)
    if sid in teams.all_hidden_worker_session_ids(
        data_dir=getattr(getattr(board, 'worktree_store', None), 'data_dir', None)
    ) or sid in cli_continuations.all_child_ids():
        return dict(decision, kind='noop', hidden=True)

    team = ctx['team']
    worktree = ctx['worktree']
    waiting = ctx['waiting_confirmation']
    decision['deploy_terminal'] = deploy_terminal
    decision['has_active_watch'] = bool(ctx['active_watches'])
    session_status = _session_status(ctx, waiting=waiting, deployment=deployment, team=team)
    is_bridge = any(is_bridge_workspace_session(row) for row in (ctx, *ctx['source_rows'].values()))

    transcript_cache = None
    ledger_loaded = False

    def load_recent(*, include_ledger=True):
        nonlocal transcript_cache, ledger_loaded
        if include_ledger and not ledger_loaded:
            ledger_loaded = True
            if not ctx.get('goal_ledger'):
                try:
                    data_dir = getattr(getattr(board, 'worktree_store', None), 'data_dir', None)
                    if sid in goal_ledger.list_public_ledger_summaries([sid], data_dir=data_dir):
                        ctx['goal_ledger'] = goal_ledger.get_session_ledger(
                            sid, data_dir=data_dir, migrate_legacy=False,
                        )
                except (OSError, ValueError, sqlite3.Error):
                    pass
        if transcript_cache is None:
            transcript_cache = _read_transcript_snapshot(board, ctx)
        return transcript_cache[:5]

    def _excluded_result(l4_hits, secret_hit, *, attach_checkpoint):
        reasons = tuple(dict.fromkeys([*decision['exclusion_reasons'], *(reason for hit, reason in (
            ('non_l3_push_android' in l4_hits, 'non_l3_push_android'),
            ('l4_path' in l4_hits or 'l4_repo' in l4_hits, 'l4'),
            (secret_hit, 'hardcoded_secret'),
        ) if hit)]))
        result = dict(decision, kind='excluded', checkpoint_status='excluded',
                      is_l4=bool(l4_hits), privacy_blocked=bool(decision['privacy_blocked'] or secret_hit),
                      exclusion_reasons=reasons)
        if attach_checkpoint:
            result['checkpoint_candidate'] = dict(restricted=True, session_id=sid,
                is_l4=result['is_l4'], privacy_blocked=result['privacy_blocked'], exists=True)
        return result

    def cached_restriction():
        scanned = transcript_cache[6]
        texts = (*scanned, *tuple(_checkpoint_texts(ctx.get('goal_ledger'))),
                 *tuple(_checkpoint_texts({key: ctx.get(key) for key in (
                     'title', 'summary_one_liner', 'project_name', 'repo_name', 'git_branch', 'cwd', 'repo_root'
                 )})))
        return detect_l4_in_text(*texts), has_hardcoded_secret_marker(*texts)

    def finish(primary):
        # Every already-read transcript must pass the same gate, even without sampling.
        if transcript_cache is not None:
            l4_hits, secret_hit = cached_restriction()
            if l4_hits or secret_hit:
                return _excluded_result(l4_hits, secret_hit, attach_checkpoint=include_checkpoint)
        if not include_checkpoint or not (runtime['checkpoint_status'] in (
            'completed', 'idle', 'waiting_confirmation', 'paused'
        ) or left_running and runtime['checkpoint_status'] != 'running'):
            return primary
        assistant, user, last_ts, assistant_ts, _ = load_recent()
        turns = transcript_cache[5]
        l4_hits, secret_hit = cached_restriction()
        if l4_hits or secret_hit:
            return _excluded_result(l4_hits, secret_hit, attach_checkpoint=True)
        git_cwd = worktree.get('worktree_path') or ctx.get('cwd') or ctx.get('repo_root') or ''
        try:
            git = (git_sampler or sample_git_context)(git_cwd)
        except (OSError, ValueError, TypeError):
            git = {}
        git = _mapping(git)
        metadata = _event_metadata(ctx, assistant, user, *tuple(_checkpoint_texts(ctx.get('goal_ledger'))))
        receipts = [url for name in ('mr_urls', 'settings_deploy_urls', 'uggt_urls')
                    for url in metadata.get(name, ())]
        receipt_batch = batch or next((entry for entry in reversed(ctx.get('batch_history') or ())
                                      if ctx['related_ids'].intersection(_explicit_sources(entry))), None)
        if receipt_batch:
            receipts.append(f"deploy:{_text(receipt_batch.get('state'))}:{_text(receipt_batch.get('target_branch'))}")
        sampled_texts = (*_checkpoint_texts(git), *receipts)
        git_l4 = detect_l4_in_text(*sampled_texts)
        git_secret = has_hardcoded_secret_marker(*sampled_texts)
        if git_l4 or git_secret:
            return _excluded_result(git_l4, git_secret, attach_checkpoint=True)
        summary = (ctx.get('summary_one_liner')
                   or _mapping(_mapping(primary.get('completion_fact')).get('event_fields')).get('summary')
                   or _mapping(_mapping(primary.get('progress_fact')).get('event_fields')).get('summary') or assistant)
        candidate = dict(restricted=False, session_id=sid, is_l4=False, privacy_blocked=False,
                         title=_text(ctx.get('title')), project_name=_text(ctx.get('project_name')),
                         topic_id=_text(ctx.get('topic_id') or ctx.get('topic_key')),
                         repo_name=_text(git.get('repo_name') or ctx.get('repo_name')
                                         or os.path.basename(_text(ctx.get('repo_root')).rstrip('/'))),
                         git_branch=_text(git.get('git_branch') or worktree.get('branch_name') or ctx.get('git_branch')), git_head=_text(git.get('git_head')),
                         diff_stat=_text(git.get('diff_stat')), dirty_files=git.get('dirty_files') or [],
                         rolling_summary=_scrub_completion_text(_text(summary), MAX_ROLLING_SUMMARY_LEN),
                         source_url=build_source_url(config.ui_base_url, sid) if validate_http_url(config.ui_base_url) else '',
                         recent_turns=turns, entity_anchors=metadata.get('entity_anchors', []),
                         external_receipts=list(dict.fromkeys(receipts))[:MAX_EXTERNAL_RECEIPTS],
                         raw_meta={'session_status': runtime['checkpoint_status'], 'provider': _text(ctx.get('provider')),
                                   'is_worktree': bool(worktree.get('worktree_path')), 'is_team': bool(team),
                                   'active_watch_count': len(ctx.get('active_watches') or ())})
        state = _checkpoint_runtime_state(ctx, waiting=waiting, deployment=deployment, team=team,
                                          assistant_msg_ts=assistant_ts, last_msg_ts=last_ts)
        candidate.update({key: state[key] for key in ('quiescent', 'has_pending_local_ops', 'turn_settled_at')})
        primary['checkpoint_candidate'] = candidate
        return primary

    if (worktree.get('state', worktree.get('status')) == 'abandoned' or
            (not waiting and (ctx.get('manual_stop_active') or ctx.get('stop_requested')
                              or ctx.get('user_cancelled') or team.get('manual_stop_active')
                              or team.get('status') == 'stopped'))):
        return finish(dict(decision, kind='close', event_fields=close_fields('user_abandoned')))

    event = None
    occurred_at = None
    if waiting:
        occurred_at = ctx['confirmation_at']
        if occurred_at is None:
            _, _, last_msg_ts, _, _ = load_recent(include_ledger=False)
            occurred_at = _positive_timestamp(last_msg_ts, *(ctx.get(field) for field in _SESSION_TIME_FIELDS))
        event = dict(tier='action_now', trigger_reason='waiting_confirmation',
                     next_action='在 Tower 打开会话，回答提问或处理待确认事项')
    elif deployment == 'deploy_blocked':
        occurred_at = _positive_timestamp(*(batch.get(field) for field in
                                            ('blocked_at', 'completed_at', 'started_at', 'queued_at')))
        event = dict(tier='action_now', trigger_reason=deployment,
                     next_action='在 Tower 查看合回或发布阻塞，并处理提示的操作')
    elif deployment == 'deploy_in_progress':
        deferred = _mapping(batch.get('deferred_install')) if _install_waiting(batch) else {}
        occurred_at = _positive_timestamp(deferred.get('started_at'), deferred.get('queued_at'),
                                          batch.get('started_at'), batch.get('queued_at'),
                                          batch.get('completed_at') if deferred else None)
        event = dict(tier='watching', trigger_reason=deployment, watch_condition='等待合回或发布结果')
    elif ctx['active_watches']:
        occurred_at = _watch_timestamp(ctx['active_watches'])
        event = dict(tier='watching', trigger_reason='async_watch', watch_condition='等待异步守望结果')
    if event is not None:
        metadata = _event_metadata(ctx)
        primary = _upsert_decision(decision, occurred_at, {**metadata, **event, 'session_status': session_status})
        if allow_natural_followup or allow_progress_fact:
            assistant, user, last_msg_ts, assistant_msg_ts, recent_users = load_recent()
            pfact = classify_progress_fact(
                ctx, session_status=session_status, assistant_text=assistant, user_text=user,
                recent_user_texts=recent_users, goal_ledger=ctx.get('goal_ledger'),
            )
            fact_at = _positive_timestamp(
                occurred_at, assistant_msg_ts, last_msg_ts, *(ctx.get(field) for field in _SESSION_TIME_FIELDS),
            )
            if pfact and fact_at is not None and int(fact_at) >= 1:
                primary['progress_fact'] = dict(
                    decision, kind='fact', event_occurred_at=int(fact_at),
                    event_fields=_merge_exit_metadata(metadata, pfact),
                )
        return finish(primary)
    if allow_natural_followup and session_status in ('completed', 'idle'):
        assistant, user, _, assistant_msg_ts, recent_users = load_recent()
        result = (
            None if is_bridge else classify_natural_followup(
                ctx, assistant_text=assistant, user_text=user, model_classifier=model_classifier,
            )
        )
        watches = classify_external_watches(ctx, assistant_text=assistant, user_text=user,
                                            goal_ledger=ctx.get('goal_ledger'))
        fact = classify_completion_fact(ctx, assistant_text=assistant, user_text=user,
                                        recent_user_texts=recent_users, goal_ledger=ctx.get('goal_ledger'),
                                        session_status=session_status)
        occurred_at = _positive_timestamp(assistant_msg_ts, *(ctx.get(field) for field in _SESSION_TIME_FIELDS))
        primary = dict(decision, kind='noop')
        if result:
            event = dict(tier='action_now', trigger_reason='session_followup', session_status=session_status, **result)
            primary = _upsert_decision(decision, occurred_at, {**_event_metadata(ctx, assistant, user), **event})
        if occurred_at is not None and int(occurred_at) >= 1:
            metadata = _event_metadata(ctx)
            if watches:
                primary['external_watches'] = []
                for watch in watches:
                    fields = _merge_exit_metadata(metadata, {k: v for k, v in watch.items()
                                                            if k not in ('primary_anchor', 'canonical_key')})
                    fields.update(tier=watch.get('tier', 'watching'), trigger_reason='external_watch')
                    primary['external_watches'].append(dict(decision, kind='upsert',
                        canonical_key=watch['canonical_key'], event_occurred_at=int(occurred_at), event_fields=fields))
            if fact:
                primary['completion_fact'] = dict(decision, kind='fact', event_occurred_at=int(occurred_at),
                                                  event_fields=_merge_exit_metadata(metadata, fact))
        return finish(primary)
    if session_status == 'running' and (allow_natural_followup or allow_progress_fact):
        assistant, user, last_msg_ts, assistant_msg_ts, recent_users = load_recent()
        pfact = classify_progress_fact(
            ctx, session_status='running', assistant_text=assistant, user_text=user,
            recent_user_texts=recent_users, goal_ledger=ctx.get('goal_ledger'),
        )
        fact_at = _positive_timestamp(
            assistant_msg_ts, last_msg_ts, *(ctx.get(field) for field in _SESSION_TIME_FIELDS),
        )
        if pfact and fact_at is not None and int(fact_at) >= 1:
            return finish(dict(
                decision, kind='noop',
                progress_fact=dict(
                    decision, kind='fact', event_occurred_at=int(fact_at),
                    event_fields=_merge_exit_metadata(_event_metadata(ctx), pfact),
                ),
            ))
    return finish(dict(decision, kind='noop'))
