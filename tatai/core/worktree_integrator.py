"""Durable, repository-scoped integration history and deployment batches."""

import copy
import json
import logging
import os
import threading
import time
import uuid

from tatai.core import worktree
from tatai.storage.stores import get_worktree_store

_INTEGRATOR_NAMESPACE = uuid.UUID('a888b6cb-f1e6-454b-a596-9cea88d32ad7')
_TITLE = '集成与发布'
_LEASE_TTL = 120.0
_RECEIPT_GRACE = 15.0
_VERIFIED = 'TOWER_DEPLOY_VERIFIED'
_FAILED = 'TOWER_DEPLOY_FAILED'
_IMPLICIT_SOURCE = 'merged_since_deploy'
_LOG = logging.getLogger(__name__)
_HOSTS = {'codex', 'claude', 'antigravity', 'team'}


def _store(board):
    return getattr(board, 'worktree_store', None) or get_worktree_store()


def integrator_session_id(repo_root):
    return str(uuid.uuid5(_INTEGRATOR_NAMESPACE, os.path.realpath(repo_root)))


def _ensure_in_tx(store, conn, root, host):
    now = time.time()
    meta = store._encode({'meta': {'next_batch_seq': 1, 'batches': [], 'events': []}}, store._INTEGRATOR_FIELDS)
    conn.execute(
        """INSERT INTO worktree_repo_integrators
           (repo_root, session_id, host, title, meta_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(repo_root) DO NOTHING""",
        (root, integrator_session_id(root), host if host in _HOSTS else 'codex', _TITLE, meta['meta_json'], now, now),
    )
    return _read_integrator(store, conn, root)


def ensure_repo_integrator(store, repo_root, *, host='codex'):
    root = os.path.realpath(repo_root)
    if row := store.get_repo_integrator(root):
        return row
    with store._write() as conn:
        return _ensure_in_tx(store, conn, root, host)


def _resolve_change_summary(merge_changes, *, deploy_summary=None):
    changes = merge_changes or {}
    summary, source = changes.get('summary'), changes.get('summary_source')
    if summary and source == 'commit':
        return summary, 'commit'
    if source == 'empty' or (changes.get('commit_count') == 0 and changes.get('file_count') == 0):
        return '无新增代码改动', 'empty'
    deploy_summary = (deploy_summary or '').strip()
    if deploy_summary and deploy_summary != '随本批主干一并发布':
        try:
            uuid.UUID(deploy_summary)
        except ValueError:
            return deploy_summary[:160], 'deploy_summary'
    if files := changes.get('files_preview'):
        names = '、'.join(os.path.basename(path) for path in files[:2])
        count = changes.get('file_count') or len(files)
        suffix = f' 等 {count} 个文件' if count >= 3 else ''
        return f'更新 {names}{suffix}', 'files'
    return '', ''


def _merge_change_fields(merge_changes, *, deploy_summary=None):
    summary, source = _resolve_change_summary(merge_changes, deploy_summary=deploy_summary)
    changes = merge_changes or {}
    return {
        'change_summary': summary, 'change_summary_source': source,
        'commit_count': changes.get('commit_count'), 'file_count': changes.get('file_count'),
        'commits': changes.get('commits') or [], 'files_preview': changes.get('files_preview') or [],
    }


def record_merge_event(board, record, result, *, deploy_requested=False, job_id=None, manual=False,
                       deploy_summary=None):
    from tatai.web.handlers import worktree as handlers

    store = _store(board)
    with board.lock, store._write() as conn:
        row = _ensure_in_tx(store, conn, os.path.realpath(record['repo_root']), record['host'])
        source = handlers._record_sid(record)
        task = board.sessions.get(source) or {}
        title = task.get('custom_title') or task.get('title') or record['meta'].get('title') or source
        events = row['meta'].get('events', [])
        if job_id and any(event.get('job_id') == job_id for event in events):
            return
        event = {
            'event_id': str(uuid.uuid4()), 'kind': 'manual_merge' if manual else 'auto_merge',
            'at': time.time(), 'source_session_id': source, 'source_title': title,
            'branch_name': record['branch_name'], 'target_branch': result['target_branch'],
            'merged_commit': result['merged_commit'], 'deploy_requested': bool(deploy_requested),
            'message': '手动合回主干' if manual else '程序自动合回主干',
        }
        if job_id:
            event['job_id'] = job_id
        changes = result.get('merge_changes')
        fields = _merge_change_fields(changes, deploy_summary=None if deploy_summary == source else deploy_summary)
        if changes or fields['change_summary']:
            event.update(fields)
        _save_integrator(store, conn, row, meta={**row['meta'], 'events': [*events, event][-50:]})


def _read_integrator(store, conn, root):
    return store._decode(conn.execute(
        'SELECT * FROM worktree_repo_integrators WHERE repo_root=?', (root,),
    ).fetchone())


def _save_integrator(store, conn, row, **fields):
    return store._update_in_tx(
        conn, 'worktree_repo_integrators', row['repo_root'],
        store._encode(fields, store._INTEGRATOR_FIELDS), None, key='repo_root',
    )


def _batches(row):
    return (row or {}).get('meta', {}).get('batches', [])


def _active_batch(row):
    return next((batch for batch in reversed(_batches(row)) if batch['batch_id'] == row['active_batch_id']), None)


def _lease_keys(batch):
    return dict(holder_kind='deploy', holder_id=batch['batch_id'], acquired_at=batch['lease_acquired_at'])


def _runtime(board):
    # Presence means that this process launched the turn and may authorize settlement.
    return vars(board).setdefault('_worktree_deploy_batches', {})


def _handoff_fields(row, batch):
    return {
        'integrator_session_id': row['session_id'], 'batch_id': batch['batch_id'],
        'batch_seq': batch['batch_seq'], 'batch_size': batch['batch_size'], 'state': batch['state'],
        'post_deploy_commit': batch['post_deploy_commit'], 'target_branch': batch['target_branch'],
        'target_commit': batch['target_commit'],
    }


def _update_sources(store, conn, row, batch):
    """Update the selected jobs and the newest applicable receipt per original session."""
    fields = _handoff_fields(row, batch)
    seq = batch['batch_seq']
    message = {
        'queued': f'代码已合回 · 等待第 {seq} 批主干部署',
        'started': f'代码已合回 · 正在执行第 {seq} 批主干部署',
        'settled': f'代码已合回 · 第 {seq} 批主干部署完成',
        'blocked': f'代码已合回 · 第 {seq} 批主干部署受阻（前往集成与发布查看/重试）',
    }[batch['state']]
    now = time.time()
    for source in batch['sources']:
        job_id = source['job_id']
        if job_id:
            job = store._decode(conn.execute(
                'SELECT * FROM worktree_integration_jobs WHERE job_id=?', (job_id,),
            ).fetchone())
            if job and job['state'] in {'merged', 'skipped'} and job['merged_commit'] == source['merged_commit']:
                deployed = batch['state'] == 'settled'
                values = {'meta': dict(job['meta'], **fields)}
                if deployed:
                    values.update(state='deployed', message=message, completed_at=now)
                store._update_in_tx(
                    conn, 'worktree_integration_jobs', job_id,
                    store._encode(values, store._INTEGRATION_JOB_FIELDS), job['state'],
                    key='job_id', status_field='state',
                )
        record_id = source['record_id']
        if not record_id:
            continue
        record = store._decode(conn.execute(
            'SELECT * FROM session_worktrees WHERE session_id=?', (record_id,),
        ).fetchone())
        if not record:
            continue
        meta = record['meta']
        handoff = meta.get('deploy_handoff') or {}
        request_at = source.get('request_at') or 0
        if ((handoff.get('request_at') or 0) > request_at or handoff.get('launch_id')
                or (handoff.get('request_at') or 0) == request_at
                and handoff.get('integration_job_id') not in (None, job_id)):
            continue
        if handoff.get('deploy_session_id'):
            # The original child history remains accessible after updating the current receipt.
            from tatai.web.handlers.worktree import _deploy_entries
            meta['deploy_session_ids'] = list(_deploy_entries(record).values())
        meta['deploy_handoff'] = {
            **source['handoff'], **fields, 'repo_root': row['repo_root'], 'at': now,
            'integration_job_id': job_id, 'request_at': source.get('request_at'),
            'merged_commit': source['merged_commit'], 'message': message,
        }
        deferred = meta.get('deferred_deploy') or {}
        if deferred and batch['state'] != 'queued' and deferred.get('at') == source.get('request_at'):
            meta['deferred_deploy'] = {**deferred, 'requested': False}
        store._update_in_tx(
            conn, 'session_worktrees', record_id, store._encode({'meta': meta}, store._WORKTREE_FIELDS), None,
        )


def _save_batch(store, conn, row, batch, *, new=False, deployed_commit=None):
    meta = row['meta']
    batches = [*(_batches(row)[:-1] if not new else _batches(row)), batch]
    meta = {**meta, 'batches': batches, 'manual_request': None,
            'next_batch_seq': batch['batch_seq'] + 1}
    state = batch['state']
    active = state in {'queued', 'started'}
    fields = dict(meta=meta, status='deploying' if active else 'idle' if state == 'settled' else 'blocked',
                  active_batch_id=batch['batch_id'] if active else None,
                  active_run_session_id=batch['run_session_id'] if active else None)
    if state == 'settled':
        fields['last_deployed_commit'] = deployed_commit or batch['target_commit']
    _save_integrator(store, conn, row, **fields)
    _update_sources(store, conn, row, batch)
    if not active:
        conn.execute(
            """DELETE FROM worktree_repo_leases WHERE repo_root=? AND holder_kind='deploy'
               AND holder_id=? AND acquired_at=?""",
            (row['repo_root'], batch['batch_id'], batch['lease_acquired_at']),
        )


def _finish(board, root, batch_id, *, error=None, receipt=None, pre_deploy_sync=None, deployed_commit=None,
            restart_lost=False):
    store = _store(board)
    with board.lock, store._write() as conn:
        row = _read_integrator(store, conn, root)
        batch = _active_batch(row) if row else None
        if not batch or batch['batch_id'] != batch_id:
            return False
        if error is None and not conn.execute(
            """SELECT 1 FROM worktree_repo_leases WHERE repo_root=? AND holder_kind='deploy'
               AND holder_id=? AND acquired_at=? AND expires_at>?""",
            (root, batch_id, batch['lease_acquired_at'], time.time()),
        ).fetchone():
            error = '发布租约已失效，请核对主干部署结果'
        settled = {
            **batch, 'state': 'blocked' if error else 'settled', 'completed_at': time.time(),
            'message': error or '主干部署与验收完成', 'post_deploy_commit': receipt,
            'restart_lost': restart_lost,
        }
        if pre_deploy_sync is not None:
            settled['pre_deploy_sync'] = pre_deploy_sync
        _save_batch(store, conn, row, settled, deployed_commit=deployed_commit)
    with board.lock:
        _runtime(board).pop(batch_id, None)
    board.bump_event_seq()
    return True


def _is_implicit_source(source):
    return bool(source.get('implicit') or (source.get('request') or {}).get('source') == _IMPLICIT_SOURCE)


def _is_ancestor_safe(root, ancestor, descendant):
    if not ancestor or not descendant:
        return False
    try:
        return worktree._ancestor(root, ancestor, descendant)
    except worktree.WorktreeError:
        return False


def _source(board, record, *, job=None, handoff=None, implicit=False):
    from tatai.web.handlers import worktree as handlers

    job, handoff = job or {}, handoff or {}
    sid = job.get('bound_session_id') or handlers._record_sid(record)
    task = board.sessions.get(sid) or {}
    record_meta = record['meta']
    title = task.get('custom_title') or task.get('title') or record_meta.get('title') or sid
    commit = job.get('merged_commit') or handoff.get('merged_commit')
    branch = job.get('target_branch') or handoff.get('target_branch')
    job_meta = job.get('meta') or {}
    raw_request = handoff.get('request') or job_meta.get('deploy_request') or {}
    is_implicit = bool(implicit or raw_request.get('source') == _IMPLICIT_SOURCE)
    request = raw_request or (
        {'source': _IMPLICIT_SOURCE, 'deploy_summary': job.get('deploy_summary') or '随本批主干一并发布'}
        if is_implicit
        else {'source': 'agent_handoff', 'deploy_summary': job.get('deploy_summary') or title}
    )
    snapshot = {'request': request} if (raw_request or is_implicit) else {}
    changes = job_meta.get('merge_changes')
    if not changes and record_meta.get('merged_commit') in (None, commit):
        changes = record_meta.get('last_merge_changes')
    deploy_summary = raw_request.get('deploy_summary') or raw_request.get('deploy_prompt') or job.get('deploy_summary')
    return {
        'record_id': record['session_id'], 'job_id': job.get('job_id'),
        'session_id': sid, 'title': title, 'branch_name': job.get('branch_name') or record['branch_name'],
        'merged_commit': commit, 'target_branch': branch, 'host': record['host'],
        'request_at': handoff.get('request_at') or handoff.get('at') or job.get('updated_at'),
        'handoff': snapshot, 'implicit': is_implicit,
        'original_task': job_meta.get('deploy_context') or (
            record_meta.get('deferred_deploy_context') if handoff else None
        ),
        'request': request,
        **_merge_change_fields(changes, deploy_summary=None if deploy_summary == sid else deploy_summary),
    }


def _collect_undeployed_merges(board, store, root, records, *, branch, commit, last_deployed_commit, existing_sources):
    if not branch or not commit:
        return []
    existing_job_ids = {s['job_id'] for s in existing_sources if s.get('job_id')}
    existing_commits = {
        (s.get('record_id'), s.get('merged_commit'))
        for s in existing_sources if s.get('record_id') and s.get('merged_commit')
    }
    rows = {record['session_id']: record for record in records}
    deployed_base = (
        last_deployed_commit if _is_ancestor_safe(root, last_deployed_commit, last_deployed_commit) else None
    )
    extra = []
    for job in store.list_integration_jobs(repo_root=root, state='merged', deploy_requested=False):
        job_id = job.get('job_id')
        merged_commit = job.get('merged_commit')
        if (job_id in existing_job_ids or job.get('target_branch') != branch or not merged_commit
                or (job['worktree_session_id'], merged_commit) in existing_commits):
            continue
        record = rows.get(job['worktree_session_id'])
        if not record:
            continue
        handoff = record['meta'].get('deploy_handoff') or {}
        linked = (handoff.get('integration_job_id') == job_id or (
            not handoff.get('integration_job_id') and handoff.get('state') == 'queued'
            and handoff.get('merged_commit') == merged_commit
        ))
        if linked and (handoff.get('launch_id') or handoff.get('state') == 'started'):
            continue
        if not _is_ancestor_safe(root, merged_commit, commit):
            continue
        if deployed_base and _is_ancestor_safe(root, merged_commit, deployed_base):
            continue
        extra.append(_source(board, record, job=job, handoff=None, implicit=True))
    return extra


def _collect_sources(board, store, root, records, retry_id):
    jobs = store.list_integration_jobs(repo_root=root, state='merged', deploy_requested=True)
    rows = {record['session_id']: record for record in records}
    sources, considered = [], set()
    for job in jobs:
        record = rows.get(job['worktree_session_id'])
        if not record:
            continue
        handoff = record['meta'].get('deploy_handoff') or {}
        linked = (handoff.get('integration_job_id') == job['job_id'] or (
            not handoff.get('integration_job_id') and handoff.get('state') == 'queued'
            and handoff.get('merged_commit') == job['merged_commit']
        ))
        if linked:
            considered.add(record['session_id'])
            if handoff.get('launch_id') or handoff.get('state') == 'started':
                continue
        if job['meta'].get('state') == 'blocked' and job['meta'].get('batch_id') != retry_id:
            continue
        sources.append(_source(board, record, job=job, handoff=handoff if linked else None))

    for record_id, record in rows.items():
        if record_id in considered:
            continue
        handoff = record['meta'].get('deploy_handoff') or {}
        queued = handoff.get('state') == 'queued' and not handoff.get('launch_id')
        retry = retry_id and handoff.get('batch_id') == retry_id and handoff.get('state') == 'blocked'
        if not (queued or retry):
            continue
        job_id = handoff.get('integration_job_id')
        job = store.get_integration_job(job_id) if job_id else None
        if job and job['state'] not in {'merged', 'skipped'}:
            continue
        sources.append(_source(board, record, job=job, handoff=handoff))
    return sources


def _deploy_team_config(config):
    """Force unattended deployment teams to skip archive onboarding and all review/final gates."""
    if not isinstance(config, dict):
        return config
    cloned = copy.deepcopy(config)
    fg = cloned.get('final_gate')
    cloned['final_gate'] = {**(fg if isinstance(fg, dict) else {}), 'enabled': False}
    roles = cloned.get('roles')
    if isinstance(roles, list):
        for role in roles:
            if isinstance(role, dict):
                role['archive_mode'] = 'skip_context'
                role['review_gate'] = False
    return cloned


def _deploy_archive_policy_tag(root_session_id, *, host):
    payload = {
        'v': 1,
        'root_session_id': str(root_session_id or ''),
        'archive_mode': 'skip_context',
        'user_input': False,
        'host': str(host or ''),
        'worktree_deploy': True,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return f'<tower-archive-policy>{encoded}</tower-archive-policy>'


def _implicit_prompt_section(sources, commit, budget):
    def summary(count):
        return f'另有 {count} 笔未部署合回已包含在目标提交 {commit} 中'

    count = len(sources)
    fallback = summary(count)
    if len(fallback) > budget:
        return ''
    lines = ['本次随主干一并发布的未部署合回改动（自动归入）：']
    used = len(lines[0])
    for index, source in enumerate(sources):
        title = str(source.get('title') or source['session_id']).replace('\n', ' ')[:120]
        line = (
            f'- 原会话：{source["session_id"]}｜标题：{title}｜'
            f'来源分支：{source["branch_name"]}｜已合入提交：{source["merged_commit"]}'
        )
        if change_summary := source.get('change_summary'):
            line += '｜改动摘要：' + ' '.join(change_summary.splitlines())
        remaining = count - index - 1
        reserved = len(summary(remaining)) + 1 if remaining else 0
        if used + len(line) + 1 + reserved > budget:
            return '\n'.join([*lines, summary(remaining + 1)]) if index else fallback
        lines.append(line)
        used += len(line) + 1
    return '\n'.join(lines)


def _batch_request(row, batch, manual, *, launch_request=None):
    from tatai.core import teams
    from tatai.web.limits import MAX_PROMPT_CHARS

    root, branch, commit = row['repo_root'], batch['target_branch'], batch['target_commit']
    separator = '\n\n'
    host = row['host']
    team = None
    explicit_sources = [source for source in batch['sources'] if not _is_implicit_source(source)]
    implicit_sources = [source for source in batch['sources'] if _is_implicit_source(source)]
    item_limit = max(48, (MAX_PROMPT_CHARS - 2000) // max(1, len(explicit_sources)) - 170)
    authority_notice = '\n请核对原任务的部署授权；缺少授权时停止并回报。'
    explicit_sections = []
    for source in explicit_sources:
        intent = source['request']
        original = source.get('original_task') or source['title']
        requirement = intent.get('deploy_prompt') or intent.get('deploy_summary') or original
        context = f'原会话标题：{source["title"]}\n原任务摘要：{original[:1200]}\n部署要求：{requirement[:1200]}'
        if command := intent.get('blocked_command'):
            context += f'\n拦截命令（供核对）：{command!r}'
        if change_summary := source.get('change_summary'):
            context += '\n改动摘要：' + ' '.join(change_summary.splitlines())
        needs_authority = intent.get('source') in {'guard_blocked', 'agent_handoff'}
        details = (
            f'原会话：{source["session_id"]}\n来源分支：{source["branch_name"]}\n'
            f'已合入提交：{source["merged_commit"]}\n{context[:item_limit]}'
        )
        explicit_sections.append((details, authority_notice if needs_authority else ''))
    if launch_request is not None:
        host = launch_request['host']
        if team_config := launch_request.get('team'):
            team = {'config': team_config}
    elif explicit_sources:
        primary = explicit_sources[0]
        host = primary['host'] if primary['host'] in _HOSTS else host
        if host == 'team':
            team = teams.get_team_session(primary['session_id'], allow_migration=False)
    if host == 'team' and not team:
        previous = row['meta'].get('team_config')
        if previous:
            team = {'config': previous}
        else:
            host = 'codex'
    header = (
        f'【Tower 主干部署】集成与发布 · 第 {batch["batch_seq"]} 批\n'
        f'主仓：{root}\n目标分支：{branch}\n目标提交：{commit}'
    )
    if sync := batch.get('pre_deploy_sync'):
        header += f'\n部署前远端同步：{sync["message"]}'
    sync_enabled = batch.get('sync_remote_before_deploy', True)
    push_note = ('远端同步开启且主干配置了远端上游时，Tower 会在验收后推送部署期间产生的主干提交。'
                 if sync_enabled else '远端同步已关闭，本批部署前跳过远端同步。')
    footer = (
        '只在上述主仓执行。先确认检出的分支、HEAD 与目标提交一致，并确认工作区干净。'
        '默认主干分支代码在合并前已完成测试验证：严禁再运行全量测试、回归测试套件、代码审查或额外验收流程。'
        '请以最轻量、最快的路径直接完成构建与发布并简短回报结果；若为多 Agent 编队，直接单步执行发布，不要多轮派单或复核。'
        f'仅在部署失败时停下说明原因，并在最终答复末尾单独一行写下。\n{_FAILED}\n'
        '全量部署完成后，Tower 会按全局开关执行本地全量 git add -A 与 git commit。'
        f'部署会话内无需拆分提交或推送。{push_note}'
    )
    tail = [footer]
    if manual:
        tail.insert(0, f'用户明确发起主干发布。\n部署要求：{manual["prompt"][:1200]}')
    if not team:
        tail.append(_deploy_archive_policy_tag(row['session_id'], host=host))
    budget = MAX_PROMPT_CHARS - len(separator.join([header, *tail]))
    sections = [details + notice for details, notice in explicit_sections]
    if sum(len(section) + len(separator) for section in sections) > budget:
        # Keep authorization instructions intact even when explicit sources alone exceed the budget.
        notice_size = sum(len(notice) + len(separator) for _, notice in explicit_sections)
        detail_limit = (budget - notice_size) // len(explicit_sections)
        if detail_limit >= 48:
            sections = [details[:detail_limit] + notice for details, notice in explicit_sections]
        else:
            sections = [
                f'本批有 {len(explicit_sections)} 笔主动部署来源。请逐笔查阅批次中的原会话和部署要求。'
                '无法核对任一来源的部署要求时停止并回报。' + authority_notice
            ]
    if implicit_sources:
        remaining = budget - sum(len(section) + len(separator) for section in sections) - len(separator)
        implicit_section = _implicit_prompt_section(implicit_sources, commit, min(3000, remaining))
        if implicit_section:
            sections.append(implicit_section)
    prompt = separator.join([header, *sections, *tail])
    request = {'host': host, 'folderPath': root, 'prompt': prompt, 'worktree_mode': 'direct'}
    if team:
        request['team'] = launch_request['team'] if launch_request is not None else _deploy_team_config(team['config'])
    return request


def _claim_batch(board, store, root, records):
    from tatai.web.handlers import worktree as handlers

    in_flight, _, _ = handlers._auto_merge_turns(board)
    _, _, post_commits = handlers._main_deploy_state(board)
    if (root in post_commits or store.count_integration_jobs(repo_root=root, state=('queued', 'merging'))
            or store.get_repo_lease(root) or any(
                record['session_id'] in in_flight or (record['meta'].get('deploy_handoff') or {}).get('launch_id')
                for record in records
            )):
        return
    row = store.get_repo_integrator(root)
    if row and row['active_batch_id']:
        return
    manual = (row or {}).get('meta', {}).get('manual_request')
    sources = _collect_sources(board, store, root, records, (manual or {}).get('retry_batch_id'))
    if not (sources or manual):
        return
    if handlers.active_main_sessions(board, root) or worktree._operation_in_progress(root) or worktree.dirty_files(root):
        return
    branch = worktree._branch(root)
    commit = worktree._commit(root, 'HEAD', check=False)
    sync_enabled = store.get_settings()['sync_remote_before_deploy']
    extra = _collect_undeployed_merges(
        board, store, root, records, branch=branch, commit=commit,
        last_deployed_commit=(row or {}).get('last_deployed_commit'), existing_sources=sources,
    )
    if extra:
        sources = [*sources, *extra]
    row = row or ensure_repo_integrator(store, root, host=sources[0]['host'])
    batch_id = str(uuid.uuid4())
    lease = store.acquire_repo_lease(
        root, holder_kind='deploy', holder_id=batch_id, owner_session_id=row['session_id'], lease_ttl=_LEASE_TTL,
    )
    if not lease:
        return
    batch = None
    try:
        with store._write() as conn:
            row = _read_integrator(store, conn, root)
            waiting = conn.execute(
                """SELECT 1 FROM worktree_integration_jobs
                   WHERE repo_root=? AND state IN ('queued', 'merging') LIMIT 1""", (root,),
            ).fetchone()
            if row['active_batch_id'] or waiting:
                return
            candidate = {
                'batch_id': batch_id, 'batch_seq': row['meta'].get('next_batch_seq', 1),
                'target_branch': branch, 'target_commit': commit, 'state': 'queued',
                'run_session_id': None, 'launch_id': str(uuid.uuid4()), 'batch_size': len(sources),
                'job_ids': [s['job_id'] for s in sources if s['job_id']], 'sources': sources,
                'source_sessions': [
                    {key: s[key] for key in (
                        'session_id', 'title', 'branch_name', 'merged_commit', 'implicit',
                        'change_summary', 'change_summary_source', 'commit_count', 'file_count', 'commits',
                        'files_preview',
                    )}
                    for s in sources
                ],
                'started_at': None, 'completed_at': None, 'queued_at': time.time(),
                'message': '正在同步主干与远端上游' if sync_enabled else '已收集待发布改动，正在准备主干部署',
                'post_deploy_commit': None, 'sync_remote_before_deploy': sync_enabled,
                'lease_acquired_at': lease['acquired_at'], 'manual_prompt': (manual or {}).get('prompt'),
            }
            request = _batch_request(row, candidate, manual)
            candidate['host'] = request['host']
            if request.get('team'):
                row['meta']['team_config'] = request['team']
            _save_batch(store, conn, row, candidate, new=True)
            _save_integrator(store, conn, row, host=request['host'])
        batch = candidate
        _runtime(board)[batch_id] = {'committing': False, 'launching': True, 'syncing': sync_enabled}
        return batch, request
    finally:
        if batch is None:
            store.release_repo_lease(root, holder_kind='deploy', holder_id=batch_id,
                                     acquired_at=lease['acquired_at'])


def check_launch(board, batch):
    """Check the reserved checkout again immediately before calling a host."""
    from tatai.web.handlers import worktree as handlers

    store = _store(board)
    root = batch['repo_root']
    lease = store.get_repo_lease(root)
    if not lease or any(lease[key] != value for key, value in _lease_keys(batch).items()):
        raise handlers.WorktreeRequestError('主干部署租约已失效', 409)
    if (handlers.active_main_sessions(board, root) or worktree.dirty_files(root)
            or worktree._operation_in_progress(root)):
        raise handlers.WorktreeRequestError('主仓状态已变化，请检查后重试部署', 409)
    if (not batch['target_branch'] or not batch['target_commit']
            or worktree._branch(root) != batch['target_branch']
            or worktree._commit(root, 'HEAD', check=False) != batch['target_commit']):
        raise handlers.WorktreeRequestError('主仓分支或 HEAD 已变化，请检查后重试部署', 409)
    if any(source['target_branch'] != batch['target_branch'] or not source['merged_commit']
           or not worktree._ancestor(root, source['merged_commit'], batch['target_commit'])
           for source in batch['sources']):
        raise handlers.WorktreeRequestError('主仓当前分支缺少待发布提交，请检查后重试部署', 409)


def _sync_batch_before_launch(board, root, batch, request):
    from tatai.web.handlers import worktree as handlers

    store = _store(board)
    batch_id = batch['batch_id']

    def checkout_busy(repo):
        with board.lock:
            runtime = _runtime(board).get(batch_id)
            lease = store.get_repo_lease(repo)
            return (not runtime or runtime.get('stopping') or not lease
                    or any(lease[key] != value for key, value in _lease_keys(batch).items())
                    or handlers.active_main_sessions(board, repo))

    sync = worktree.sync_main_with_remote_before_deploy(
        root, expected_branch=batch['target_branch'], expected_commit=batch['target_commit'],
        active_main_fn=checkout_busy, store=store,
    )
    receipt = {key: value for key, value in sync.items() if key not in {'ok', 'branch'}}
    if not sync['ok']:
        _finish(board, root, batch_id, error=sync['message'], pre_deploy_sync=receipt)
        return None, None
    with board.lock, store._write() as conn:
        row = _read_integrator(store, conn, root)
        runtime = _runtime(board).get(batch_id)
        if not row or row['active_batch_id'] != batch_id or not runtime or runtime.get('stopping'):
            return None, None
        renewed = store._renew_repo_lease_in_tx(conn, root, **_lease_keys(batch), lease_ttl=_LEASE_TTL)
        if renewed:
            batch = {
                **_active_batch(row), 'target_commit': sync['commit'], 'pre_deploy_sync': receipt,
                'message': sync['message'], 'synced_at': time.time(),
            }
            manual = {'prompt': batch['manual_prompt']} if batch.get('manual_prompt') else None
            request = _batch_request(row, batch, manual, launch_request=request)
            _save_batch(store, conn, row, batch)
            runtime['syncing'] = False
    if not renewed:
        _finish(board, root, batch_id, error='远端同步结束时发布租约已失效，请重试部署', pre_deploy_sync=receipt)
        return None, None
    board.bump_event_seq()
    return batch, request


def _run_batch(board, root, batch, request):
    from tatai.web.handlers import worktree as handlers

    batch_id = batch['batch_id']
    try:
        if batch.get('sync_remote_before_deploy'):
            batch, request = _sync_batch_before_launch(board, root, batch, request)
            if batch is None:
                return
        with board.lock:
            runtime = _runtime(board).get(batch_id)
            if not runtime or runtime.get('stopping'):
                return
        checkout = {**batch, 'repo_root': root}
        check_launch(board, checkout)
        launch = handlers.WorktreeLaunch(
            board, request, deployment=(integrator_session_id(root), batch['launch_id'], checkout),
        )
        code, body = launch.run(handlers._session_launcher(board))
        if code >= 400:
            _finish(board, root, batch_id, error=str(body.get('error') or '主干部署会话启动失败')[:300])
        elif sid := body.get('threadId'):
            bind_launch(board, batch['launch_id'], sid=sid)
        elif not body.get('pending'):
            _finish(board, root, batch_id, error='部署宿主未返回会话 ID')
    except Exception as exc:
        _LOG.warning('Cannot launch Worktree deployment batch %s: %s', batch_id, exc)
        _finish(board, root, batch_id, error=str(exc)[:300] or '主干部署会话启动失败')
    finally:
        with board.lock:
            if runtime := _runtime(board).get(batch_id):
                runtime['launching'] = False
                runtime['syncing'] = False


def dispatch_deployments(board, records, occupied=(), *, roots=None):
    store = _store(board)
    by_root = {}
    for record in records:
        if record['managed_by_tower']:
            by_root.setdefault(record['repo_root'], []).append(record)
    for row in store.list_repo_integrators():
        if row['meta'].get('manual_request'):
            by_root.setdefault(row['repo_root'], [])
    pending = []
    with board.lock:
        for root, rows in by_root.items():
            if root in occupied or roots is not None and root not in roots:
                continue
            try:
                if claimed := _claim_batch(board, store, root, rows):
                    pending.append((root, *claimed))
            except (OSError, worktree.WorktreeError):
                _LOG.warning('Cannot inspect Worktree deployment checkout %s', root, exc_info=True)
    if pending:
        board.bump_event_seq()
    for root, batch, request in pending:
        worker = threading.Thread(
            target=_run_batch, args=(board, root, batch, request),
            name=f'worktree-auto-merge-deploy-{batch["batch_id"][:8]}', daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            _finish(board, root, batch['batch_id'], error='无法启动主干部署')


def _launch_batch(store, launch_id):
    for row in store.list_repo_integrators():
        for batch in reversed(_batches(row)):
            if batch['launch_id'] == launch_id:
                return row, batch
    return None, None


def bind_launch(board, launch_id, *, sid=None, error=None, authoritative=False):
    store = _store(board)
    with board.lock:
        row, batch = _launch_batch(store, launch_id)
        if not batch:
            return False
        root, batch_id = row['repo_root'], batch['batch_id']
        if error and row['active_batch_id'] == batch_id:
            _finish(board, root, batch_id, error=error)
            return True
        if not sid:
            return True
        previous = batch['run_session_id']
        if previous and previous != sid and not authoritative:
            return True
        if task := (getattr(board, 'sessions', None) or {}).get(sid):
            task.pop('is_team_worker', None)
        followup = (getattr(board, 'followups', {}) or {}).get(sid) or {}
        submitted_at = followup.get('submitted_at')
        if previous == sid and (batch.get('deploy_submitted_at') or not submitted_at):
            return True
        bound = {
            **batch, 'run_session_id': sid, 'run_session_ids': list(dict.fromkeys(
                [*batch.get('run_session_ids', []), *([previous] if previous else []), sid],
            )),
        }
        with store._write() as conn:
            row = _read_integrator(store, conn, root)
            if row['active_batch_id'] == batch_id:
                bound.update(state='started', started_at=batch['started_at'] or time.time(),
                             deploy_submitted_at=submitted_at,
                             message='正在主仓执行部署与验收')
                _save_batch(store, conn, row, bound)
            else:
                meta = row['meta']
                _save_integrator(store, conn, row, meta={**meta, 'batches': [
                    bound if item['batch_id'] == batch_id else item for item in _batches(row)
                ]})
    board.bump_event_seq()
    return True


def recover_antigravity_launch(board, launch_id):
    from tatai.web.handlers import worktree as handlers

    with board.lock:
        row, batch = _launch_batch(_store(board), launch_id)
        if not batch or batch['host'] != 'antigravity':
            return False
        handlers._restore_antigravity_deploy_launch(
            board, {'session_id': row['session_id'], 'repo_root': row['repo_root'], 'meta': {'title': _TITLE}},
            launch_id,
        )
    return True


def _verification_receipt(board, sid, target):
    """Read the final answer of the clean child turn, ignoring setup prompts and tool output."""
    from tatai.core.transcripts import read_transcript

    for message in reversed(read_transcript(board, sid).get('messages', ())):
        if message.get('role') == 'user':
            break
        text = message.get('text')
        if (message.get('role') != 'assistant' or not isinstance(text, str) or not text.strip()
                or message.get('tool_only') or message.get('phase') not in ('final_answer', None, '')):
            continue
        last_line = text.strip().splitlines()[-1].strip().strip('`')
        return last_line == f'{_VERIFIED} {target}' if last_line.startswith((_VERIFIED, _FAILED)) else None
    return None


def _settle_batch(board, row, batch):
    from tatai.web.handlers import worktree as handlers

    store = _store(board)
    root, batch_id = row['repo_root'], batch['batch_id']
    sid, branch, target = batch['run_session_id'], batch['target_branch'], batch['target_commit']
    receipt = None
    try:
        if handlers._native_codex_questions_pending(board, sid):
            raise worktree.WorktreeError('部署会话仍有待回答的问题')
        with board.lock:
            submitted = (board.followups.get(sid) or {}).get('submitted_at')
            initial_submit = batch.get('deploy_submitted_at')
            changed_turn = initial_submit and submitted and initial_submit != submitted
            if (handlers._deploy_turn_state(board, sid) != 'completed' or changed_turn
                    or not store.renew_repo_lease(root, **_lease_keys(batch), lease_ttl=_LEASE_TTL)):
                raise worktree.WorktreeError('部署会话或租约已变化，请核对验收状态')
        verified = _verification_receipt(board, sid, target)
        if verified is False:
            raise worktree.WorktreeError('主干部署失败，请查看部署终答')
        if (worktree._branch(root) != branch or not worktree._ancestor(root, target, 'HEAD')
                or any(not worktree._ancestor(root, source['merged_commit'], target) for source in batch['sources'])):
            raise worktree.WorktreeError('发布提交与当前主干不符，请核对部署结果')
        settings = store.get_settings()
        if settings['auto_commit_main_after_deploy']:
            result = worktree.auto_commit_main_after_deploy(
                root, active_main_fn=lambda repo: handlers.active_main_sessions(board, repo, exclude_session_id=sid),
                expected_branch=branch, store=store,
            )
            receipt = handlers._commit_receipt(
                branch, result['state'], result['message'], blocker=result.get('blocker'),
                **{key: result[key] for key in ('commit', 'flagged_files', 'reason', 'file_count') if key in result},
            )
            if not result['ok']:
                raise worktree.WorktreeError(result['message'])
        final_head = worktree._commit(root, 'HEAD')
        deployed_commit = None
        if settings['sync_remote_before_deploy'] and final_head != target:
            if (handlers.active_main_sessions(board, root, exclude_session_id=sid)
                    or not worktree._ancestor(root, target, final_head)):
                raise worktree.WorktreeError('部署后主干已变化，请核对部署提交')
            pushed = worktree.push_main_to_remote(root, expected_branch=branch, expected_commit=final_head, store=store)
            if not receipt or receipt.get('state') != 'committed':
                receipt = handlers._commit_receipt(branch, 'committed', '部署期间已提交主干', commit=final_head)
            receipt = handlers._apply_post_deploy_push(receipt, pushed)
            if not pushed['ok']:
                raise worktree.WorktreeError(pushed['message'])
            if pushed['pushed']:
                deployed_commit = final_head
        _finish(board, root, batch_id, receipt=receipt, deployed_commit=deployed_commit)
    except Exception as exc:
        _LOG.warning('Cannot settle Worktree deployment batch %s: %s', batch_id, exc)
        _finish(board, root, batch_id, error=str(exc)[:300] or '主干部署未通过验收', receipt=receipt)
    finally:
        with board.lock:
            if runtime := _runtime(board).get(batch_id):
                runtime['committing'] = False


def _settle_lost_team_turn(board, sid, reason):
    from tatai.core import team_orchestrator, teams

    if not sid or not teams.is_team_session(sid):
        return
    state = (teams.get_team_session(sid, allow_migration=False) or {}).get('state') or {}
    checkpoint = state.get('checkpoint')
    if checkpoint and checkpoint.get('kind') == 'service_restart':
        team_orchestrator._fail_interrupted_team_session(board, sid, reason, expected_checkpoint=checkpoint)


def lost_deploy_children(board):
    return {
        sid for row in _store(board).list_repo_integrators() for batch in _batches(row)
        if batch.get('restart_lost')
        for sid in (batch['run_session_id'], *batch.get('run_session_ids', [])) if sid
    }


def inactive_deploy_children(board):
    active_ids = set()
    inactive_ids = set()
    for row in _store(board).list_repo_integrators():
        active_batch_id = row.get('active_batch_id')
        for batch in _batches(row):
            sids = [sid for sid in (batch['run_session_id'], *batch.get('run_session_ids', [])) if sid]
            if active_batch_id and batch['batch_id'] == active_batch_id:
                active_ids.update(sids)
            elif batch.get('restart_lost') or batch.get('state') in {'blocked', 'settled'}:
                inactive_ids.update(sids)
    return inactive_ids - active_ids


def reconcile_deployments(board, *, restarting=False):
    """Renew running leases and close completed, stopped or lost batches."""
    from tatai.core import teams
    from tatai.web.handlers import worktree as handlers

    store = _store(board)
    pending = []
    with board.lock:
        for row in store.list_repo_integrators(status='deploying'):
            batch = _active_batch(row)
            if not batch:
                continue
            root, batch_id = row['repo_root'], batch['batch_id']
            runtime = _runtime(board).get(batch_id)
            if restarting or not runtime:
                reason = '服务重启后部署失联，请核对后重试'
                _finish(board, root, batch_id, error=reason, restart_lost=True)
                if restarting:
                    _settle_lost_team_turn(board, batch['run_session_id'], reason)
                continue
            if not store.renew_repo_lease(root, **_lease_keys(batch), lease_ttl=_LEASE_TTL):
                _finish(board, root, batch_id, error='发布租约已失效，请核对后重试')
                continue
            if (runtime['committing'] or runtime.get('syncing') or runtime.get('stopping')
                    or runtime.get('check_after', 0) > time.monotonic()):
                continue
            sid = batch['run_session_id']
            if not sid or sid not in board.sessions:
                if time.time() - (batch.get('synced_at') or batch['queued_at']) >= _LEASE_TTL:
                    _finish(board, root, batch_id, error='部署宿主未返回可观测会话，请核对后重试')
                continue
            if runtime['launching']:
                continue
            if batch.get('host') != 'team' and (task := board.sessions.get(sid)) and task.get('is_team_worker'):
                if not teams.root_for_worker_session(sid):
                    task.pop('is_team_worker', None)
            turn_state = handlers._deploy_turn_state(board, sid)
            if turn_state == 'running':
                continue
            if turn_state != 'completed':
                _finish(board, root, batch_id, error='主干部署未通过验收或已停止，请查看批次结果')
                continue
            runtime['committing'] = True
            pending.append((row, batch))
        if restarting:
            for lease in store.list_repo_leases():
                root = lease['repo_root']
                if (lease['holder_kind'] == 'deploy' and lease['owner_session_id'] == integrator_session_id(root)
                        and not (_active_batch(store.get_repo_integrator(root) or {'active_batch_id': None}))):
                    store.release_repo_lease(root, holder_kind='deploy', holder_id=lease['holder_id'],
                                             acquired_at=lease['acquired_at'])
    for row, batch in pending:
        worker = threading.Thread(
            target=_settle_batch, args=(board, row, batch),
            name=f'worktree-post-deploy-{batch["batch_id"][:8]}', daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            _finish(board, row['repo_root'], batch['batch_id'], error='无法启动部署后验收')


def integrator_row(board, sid):
    row = _store(board).get_repo_integrator_by_session(sid)
    row_sid = row.get('session_id') if isinstance(row, dict) else None
    if isinstance(row_sid, str) and row_sid and row_sid == sid:
        return row
    return None


def deployment_children(row):
    return [{**_public_batch(batch), 'session_id': batch['run_session_id']}
            for batch in _batches(row) if batch['run_session_id']]


def child_ids(row):
    return {sid for batch in _batches(row) for sid in (
        batch['run_session_id'], batch['launch_id'], *batch.get('run_session_ids', []),
    ) if sid}


def integrator_parent(board, child_sid):
    return next((row['session_id'] for row in _store(board).list_repo_integrators() if child_sid in child_ids(row)), None)


def hidden_session_ids(board):
    return {sid for row in _store(board).list_repo_integrators() for sid in child_ids(row)}


def _public_batch(batch):
    fields = {key: batch[key] for key in (
        'batch_id', 'batch_seq', 'target_branch', 'target_commit', 'state', 'run_session_id', 'launch_id',
        'job_ids', 'source_sessions', 'batch_size', 'started_at', 'completed_at', 'queued_at', 'message',
        'post_deploy_commit',
    )}
    return {**fields, 'pre_deploy_sync': batch.get('pre_deploy_sync')}


def integrator_runtime_fields(board, task):
    info = task['integrator']
    child = board.sessions.get(info['active_run_session_id']) or {}
    return {
        'app_unread': task['last_activity_at'] > (getattr(board, 'read_markers', {}) or {}).get(task['session_id'], 0),
        'turn_id': child.get('turn_id'),
        'turn_started_at': child.get('turn_started_at') or (info['active_batch'] or {}).get('started_at'),
    }


def integrator_session_views(board, *, session_id=None):
    store = _store(board)
    with board.lock:
        views = []
        rows = [store.get_repo_integrator_by_session(session_id)] if session_id else store.list_repo_integrators()
        for row in rows:
            if not row:
                continue
            root, sid = row['repo_root'], row['session_id']
            batches = _batches(row)
            events = row['meta'].get('events', [])
            active = _active_batch(row)
            latest = max([row['created_at'], *[event['at'] for event in events], *[
                batch.get('completed_at') or batch.get('started_at') or batch['queued_at'] for batch in batches
            ]])
            view = {key: row[key] for key in ('repo_root', 'host', 'title', 'active_run_session_id',
                                               'active_batch_id', 'status', 'last_deployed_commit')}
            manual = row['meta'].get('manual_request')
            pending = _collect_sources(board, store, root, store.list_worktrees(repo_root=root),
                                       (manual or {}).get('retry_batch_id'))
            latest_batch = batches[-1] if batches else None
            active_sources = {(s['job_id'], s['record_id'], s['request_at']) for s in (active or {}).get('sources', ())}
            view.update(
                batches=[_public_batch(batch) for batch in batches], events=events,
                latest_batch=_public_batch(latest_batch) if latest_batch else None,
                active_batch=_public_batch(active) if active else None, pending=bool(manual),
                pending_merge_count=store.count_integration_jobs(repo_root=root, state=('queued', 'merging')),
                pending_deploy_count=(
                    sum((source['job_id'], source['record_id'], source['request_at']) not in active_sources
                        for source in pending) + int(bool(manual) and not pending)
                ),
                repo_lease=store.get_repo_lease(root),
                target_branch=(active or latest_batch or (events[-1] if events else {})).get('target_branch'),
            )
            task = {
                'session_id': sid, 'is_repo_integrator': True, 'provider': row['host'], 'title': _TITLE,
                'auto_title': _TITLE, 'repo_root': root, 'cwd': root, 'project_root': root,
                'project_name': os.path.basename(root), 'status': 'running' if active else 'completed',
                'updated_at': latest, 'created_at': row['created_at'], 'last_activity_at': latest,
                'created_by_board': True, 'integrator': view, 'worktree_deploy_running': bool(active),
            }
            task.update(integrator_runtime_fields(board, task))
            views.append(task)
        return views


def mark_read(board, sid):
    from tatai.core.board import _INITIAL_READ_MARKERS_FILE, _state_target
    from tatai import paths
    from tatai.storage.stores import save_read_marker

    with board.lock:
        task = next(iter(integrator_session_views(board, session_id=sid)), None)
        if not task:
            return False
        seen = max(board.read_markers.get(sid, 0), task['last_activity_at'])
        directory, sources = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
        save_read_marker(directory, sid, seen, extra_sources=sources)
        board.read_markers[sid] = seen
    board.bump_event_seq()
    return True


def request_deployment(board, sid, payload):
    from tatai.core.dispatch import wake_worktree_waiters
    from tatai.web.handlers.worktree import WorktreeRequestError, _optional_text

    prompt = (_optional_text(payload, 'deploy_prompt') or _optional_text(payload, 'prompt') or '').strip()
    retry_id = _optional_text(payload, 'batch_id') or _optional_text(payload, 'retry_batch_id')
    store = _store(board)
    with board.lock:
        row = store.get_repo_integrator_by_session(sid)
        if not row:
            raise WorktreeRequestError('仓库集成会话不存在', 404)
        if row['active_batch_id'] or row['meta'].get('manual_request'):
            raise WorktreeRequestError('主干部署已在排队或执行中', 409)
        latest = _batches(row)[-1] if _batches(row) else {}
        if retry_id and not any(
            batch['batch_id'] == retry_id and batch['state'] == 'blocked' for batch in _batches(row)
        ):
            raise WorktreeRequestError('该部署批次已变化，请刷新后重试', 409)
        if not retry_id and latest.get('state') == 'blocked' and payload.get('retry', True) is not False:
            retry_id = latest['batch_id']
        prior_prompt = next((batch.get('manual_prompt') for batch in _batches(row) if batch['batch_id'] == retry_id), None)
        store.update_repo_integrator(row['repo_root'], meta={
            **row['meta'], 'manual_request': {
                'retry_batch_id': retry_id,
                'prompt': prompt or prior_prompt or '按仓库约定以最轻量方式直接部署当前主分支（默认主干代码已测试通过，不跑全量测试或复核）。',
            },
        })
    board.bump_event_seq()
    wake_worktree_waiters(board)
    return 202, {'ok': True, 'session_id': sid, 'integrator_session_id': sid, 'state': 'queued'}


def stop_target(board, sid):
    row = integrator_row(board, sid)
    if not row:
        return None, None
    return row, _active_batch(row)


def reserve_stop(board, batch):
    with board.lock:
        runtime = _runtime(board).get(batch['batch_id'])
        if not runtime or runtime['committing'] or runtime.get('stopping'):
            return False
        runtime['stopping'] = True
        return True


def release_stop(board, batch):
    with board.lock:
        if runtime := _runtime(board).get(batch['batch_id']):
            runtime.pop('stopping', None)


def stopped(board, row, batch):
    return _finish(board, row['repo_root'], batch['batch_id'], error='主干部署已收到停止请求，请核对后重试')
