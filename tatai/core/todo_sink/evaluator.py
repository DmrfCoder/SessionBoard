"""Project Tower's authoritative session state into a single personal Todo."""

from contextlib import nullcontext
import os
import sqlite3
from types import SimpleNamespace
import time

import cli_continuations

from tatai.core import goal_ledger, schedule_store, teams
from tatai.core.followup_state import single_model_task_view
from tatai.core.transcripts import read_transcript

from .filters import classify_natural_followup, evaluate_exclusion
from .schema import extract_entity_anchors, extract_mr_urls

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


def _timestamp(value):
    return value if type(value) in (int, float) else 0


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
        if max(_timestamp(view.get(key)) for key in ('last_activity_at', 'updated_at')) < since:
            continue
        if not board_archived(view, archives.get(sid)):
            visible.append(view)
    return visible


def _batches(store, repo_root):
    if store is None or not repo_root:
        return []
    return _record_batches(store.get_repo_integrator(repo_root))


def _record_batches(record):
    return [
        batch for batch in _mapping(_mapping(record).get('meta')).get('batches', ())
        if isinstance(batch, dict) and batch.get('kind') != 'troubleshoot'
    ]


def _sources(batch):
    return [source['session_id'] for source in batch.get('sources', ())
            if isinstance(source, dict) and _text(source.get('session_id'))]


def _install_waiting(batch):
    return _mapping(batch.get('deferred_install')).get('status') == 'waiting'


def _dismissed(batch):
    return batch.get('state') == 'dismissed' or bool(batch.get('dismissed'))


def _batch_time(batch):
    return max(_timestamp(batch.get(key)) for key in ('completed_at', 'settled_at', 'started_at', 'queued_at'))


def _job_time(job):
    return next((_timestamp(job[key]) for key in ('blocked_at', 'updated_at', 'created_at')
                 if _timestamp(job.get(key)) > 0), 0)


def find_superseded_blocked_sessions(worktree_store, repo_root, target_branch, *,
                                      settled_batch_id=None, exclude_session_ids=()):
    if worktree_store is None or not repo_root or not target_branch:
        return []
    history = [batch for batch in _batches(worktree_store, repo_root)
               if batch.get('target_branch') == target_branch]
    settled_index = next((
        i for i in reversed(range(len(history))) if history[i].get('state') == 'settled'
        and (settled_batch_id is None or history[i].get('batch_id') == settled_batch_id)
    ), None)
    if settled_index is None:
        return []
    settled_at = _batch_time(history[settled_index])
    candidates = []
    # A later batch for the same source can represent a fresh pending episode.
    newer_sources = {sid for batch in history[settled_index + 1:] for sid in _sources(batch)}
    for batch in history[:settled_index]:
        if batch.get('state') == 'blocked' and not _dismissed(batch) and not _install_waiting(batch):
            candidates.extend(_sources(batch))
    for job in worktree_store.list_integration_jobs(repo_root=repo_root, state='blocked'):
        blocked_at = _job_time(job)
        if (job.get('repo_root', repo_root) == repo_root and job.get('target_branch') == target_branch
                and 0 < blocked_at < settled_at):
            candidates.append(job.get('bound_session_id') or job.get('worktree_session_id'))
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
        'exclusion_reasons': tuple(dict.fromkeys(reason for decision in decisions for reason in decision.reasons)),
    }


def _enrich_context(board, ctx, snapshot=None):
    sid = ctx['session_id']
    store = getattr(board, 'worktree_store', None)
    team = ctx['team']
    rows = (ctx, *ctx['source_rows'].values())
    ctx['waiting_confirmation'] = (
        any(row.get(key) for row in rows for key in ('pending_questions', 'desktop_awaiting_question',
                                                   'needs_input', 'awaiting_question', 'needs_approval',
                                                   'pending_approvals'))
        or any(row.get('awaiting') in ('question', 'approval') for row in rows)
        or any(item.get('confirmation_pending') for item in ctx['source_followups'].values())
        or team.get('status') == 'paused_checkpoint'
        or _mapping(team.get('checkpoint')).get('kind') == 'design_confirm'
    )
    pending = getattr(getattr(board, 'approvals', None), 'pending', None)
    ids = set(ctx['source_rows'])
    ids.update(i for row in rows if isinstance(i := row.get('native_session_id'), str) and i)
    if callable(pending) and not ctx['waiting_confirmation']:
        ctx['waiting_confirmation'] = any(pending(candidate) for candidate in ids)
    if not ctx['waiting_confirmation']:
        ctx['waiting_confirmation'] = _has_pending_question(board, ids, ctx['source_followups'])

    ctx['active_watches'] = []
    for watch in schedule_store.list_active_watches():
        target = _mapping(watch.get('target_config'))
        escalation = _mapping(_mapping(target.get('escalate_target')).get('target_config'))
        origin_ids = (watch.get('created_by_session_id'), target.get('session_id'), escalation.get('session_id'))
        if any(cid and (cid in ids or resolve_session_root(board, cid) == sid) for cid in origin_ids):
            ctx['active_watches'].append(watch)

    ctx['integration_job'] = {}
    ctx['batch_history'] = []
    if store is not None:
        record_id = ctx['worktree'].get('session_id') or sid
        job = _mapping(store.get_latest_integration_job(record_id))
        ctx['integration_job'] = job
        repo_root = ctx['repo_root'] or job.get('repo_root') or ctx.get('project_root')
        integrators = None if snapshot is None else snapshot['repo_integrators']
        if integrators is None:
            ctx['batch_history'] = _batches(store, repo_root)
        else:
            integrator = next((row for row in integrators if row['repo_root'] == str(repo_root)), None)
            ctx['batch_history'] = _record_batches(integrator)
        if not ctx['batch_history'] and not ctx['repo_root'] and not job:
            # Implicit deployments may name an ordinary board session without a worktree.
            for record in store.list_repo_integrators() if integrators is None else integrators:
                batches = _record_batches(record)
                if any(ids.intersection(_sources(batch)) for batch in batches):
                    ctx['batch_history'] = batches
                    break
    ctx['related_ids'] = ids


def _has_pending_question(board, ids, followups):
    for name in ('claude_waits', 'antigravity_waits'):
        pending = getattr(getattr(board, name, None), 'pending', None)
        if callable(pending) and any(pending(sid, 'question') for sid in ids):
            return True
    for item in followups.values():
        pending = getattr(item.get('bridge'), 'pending_questions', None)
        if callable(pending) and pending():
            return True
    cache = _mapping(getattr(getattr(board, 'questions', None), 'cache', None))
    return any(isinstance(entry, tuple) and len(entry) > 1 and _mapping(entry[1]).get('pending')
               for sid in ids if (entry := cache.get(sid)))


def _read_last_messages(board, ctx):
    try:
        transcript = read_transcript(board, ctx['session_id'], copy_result=False)
        texts = {}
        for message in reversed(transcript.get('messages', ())):
            if not isinstance(message, dict) or message.get('synthetic'):
                continue
            role = message.get('role')
            if role in ('assistant', 'user') and role not in texts and isinstance(message.get('text'), str):
                texts[role] = message['text']
                if len(texts) == 2:
                    break
        return texts.get('assistant', ''), texts.get('user', '')
    except Exception:
        return '', ''


def extract_session_context(board, session_id, *, include_transcript=False, blacklist=None, metadata_only=False):
    from tatai.core import events

    store = getattr(board, 'worktree_store', None)
    snapshot = events._worktree_snapshot(board, store) if store is not None else None
    ctx = _metadata_context(board, session_id, snapshot)
    ctx.update(_exclusion(ctx, blacklist))
    if ctx['exclusion_reasons']:
        return {key: ctx[key] for key in ('session_id', 'is_l4', 'is_self_meta', 'exclusion_reasons')}
    if metadata_only or not ctx['exists'] or ctx['archived']:
        return ctx
    _enrich_context(board, ctx, snapshot)
    if include_transcript and not ctx['archived'] and _visible(board, ctx, set(), set(), _hidden_deploys(board)):
        ctx['assistant_text'], ctx['user_text'] = _read_last_messages(board, ctx)
    return ctx


def _deployment(ctx):
    """Return the live deployment and the terminal reason proved by its history."""
    history = ctx['batch_history']
    ids = ctx['related_ids']
    linked = [(i, b) for i, b in enumerate(history) if ids.intersection(_sources(b))]
    job = ctx['integration_job']
    terminal = None
    if linked:
        index, batch = linked[-1]
        state, branch = batch.get('state'), batch.get('target_branch')
        later = [
            b for b in history[index + 1:] if branch and b.get('target_branch') == branch
            and (b.get('state') == 'settled' or _dismissed(b))
        ]
        if _dismissed(batch) or state == 'settled':
            terminal = 'deploy_settled'
        elif state == 'blocked' and later:
            terminal = 'superseded' if later[-1].get('state') == 'settled' else 'deploy_settled'
        elif state == 'blocked' and not _install_waiting(batch):
            return 'deploy_blocked', None
        elif state in ('queued', 'started') or (state == 'blocked' and _install_waiting(batch)):
            return 'deploy_in_progress', None

    if job.get('state') == 'blocked':
        branch = job.get('target_branch')
        blocked_at = _job_time(job)
        if any(branch and b.get('target_branch') == branch and b.get('state') == 'settled'
               and 0 < blocked_at < _batch_time(b) for b in history):
            terminal = terminal or 'superseded'
        else:
            return 'deploy_blocked', None
    elif job.get('state') in ('queued', 'merging'):
        return 'deploy_in_progress', None
    return None, terminal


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
    return fields


def close_fields(reason):
    return {'trigger_reason': reason, 'close_reason': _CLOSE_TEXT[reason]}


def evaluate_session_todo(board, session_id, *, config, allow_natural_followup=False,
                          model_classifier=None, now=None, hidden_deploys=None):
    ctx = extract_session_context(board, session_id, blacklist=config.privacy_blacklist)
    decision = {key: ctx[key] for key in ('session_id', 'is_l4', 'is_self_meta', 'exclusion_reasons')}
    if ctx['exclusion_reasons']:
        return dict(decision, kind='excluded')
    decision['activity_at'] = max(_timestamp(ctx.get(key)) for key in ('prompt_at', 'turn_started_at'))
    if not ctx['exists'] or ctx['archived']:
        return dict(decision, kind='close', event_fields=close_fields('session_archived'))
    sid = ctx['session_id']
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
    if (worktree.get('state', worktree.get('status')) == 'abandoned' or
            (not waiting and (ctx.get('manual_stop_active') or ctx.get('stop_requested')
                              or ctx.get('user_cancelled') or team.get('manual_stop_active')
                              or team.get('status') == 'stopped'))):
        return dict(decision, kind='close', event_fields=close_fields('user_abandoned'))

    deployment, deploy_terminal = _deployment(ctx)
    decision['deploy_terminal'] = deploy_terminal
    decision['has_active_watch'] = bool(ctx['active_watches'])
    event = None
    if waiting:
        event = dict(tier='action_now', trigger_reason='waiting_confirmation',
                     next_action='在 Tower 打开会话，回答提问或处理待确认事项')
    elif deployment == 'deploy_blocked':
        event = dict(tier='action_now', trigger_reason=deployment,
                     next_action='在 Tower 查看合回或发布阻塞，并处理提示的操作')
    elif deployment == 'deploy_in_progress':
        event = dict(tier='watching', trigger_reason=deployment, watch_condition='等待合回或发布结果')
    elif ctx['active_watches']:
        event = dict(tier='watching', trigger_reason='async_watch', watch_condition='等待异步守望结果')
    if event is not None:
        return dict(decision, kind='upsert', event_fields={**_event_metadata(ctx), **event})
    if (allow_natural_followup and ctx.get('status') == 'completed' and not ctx.get('status_pending')
            and team.get('status') != 'running'):
        if not ctx.get('goal_ledger'):
            try:
                data_dir = getattr(getattr(board, 'worktree_store', None), 'data_dir', None)
                if sid in goal_ledger.list_public_ledger_summaries([sid], data_dir=data_dir):
                    ctx['goal_ledger'] = goal_ledger.get_session_ledger(sid, data_dir=data_dir,
                                                                       migrate_legacy=False)
            except (OSError, ValueError, sqlite3.Error):
                pass
        assistant, user = _read_last_messages(board, ctx)
        result = classify_natural_followup(ctx, assistant_text=assistant, user_text=user,
                                           model_classifier=model_classifier)
        if result:
            event = dict(tier='action_now', trigger_reason='session_followup', **result)
            return dict(decision, kind='upsert', event_fields={**_event_metadata(ctx, assistant, user), **event})
    return dict(decision, kind='noop')
