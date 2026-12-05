"""Persist wait-in-main launches until the primary checkout of a repo is idle."""
import time

from tatai.core.worktree import WorktreeError, dirty_files, resolve_repo_root

_ACTIVE_QUEUE_STATUSES = ('waiting', 'dispatching')
_INTERRUPTED_LAUNCH = '排队唤醒中断，请重新发起或改用 Worktree 并行'


def enqueue_waiter(store, *, session_id, repo_root, host, title, payload, waiting_for):
    """Enqueue a board session once. Retries return its existing queue state."""
    root = resolve_repo_root(repo_root)
    if root is None:
        raise WorktreeError('排队目录不属于 Git 仓库')
    result = store.enqueue_waiter(
        session_id, repo_root=root, host=host, title=title,
        payload=payload, waiting_for=list(waiting_for or ()),
    )
    if result is not None:
        return result
    existing = store.get_waiter(session_id)
    if existing is None or existing['repo_root'] != root:
        raise WorktreeError('会话 ID 已用于其他仓库')
    return existing


def list_waiters(store, *, repo_root=None, active_only=True):
    if repo_root is not None:
        # Preserve visibility after a repository is moved or deleted.
        repo_root = resolve_repo_root(repo_root) or str(repo_root)
    return store.list_waiters(
        repo_root=repo_root, status=_ACTIVE_QUEUE_STATUSES if active_only else None,
    )


def get_waiter(store, session_id):
    return store.get_waiter(session_id)


def reconcile_wait_queue(store) -> dict:
    """Release stale claims at startup without retrying uncertain launches."""
    return {'recovered': store.fail_interrupted_waiters('服务重启中断了排队唤醒，请重新发起或改用 Worktree 并行')}


def cancel_waiter(store, session_id):
    """Cancel a waiting session. The dispatcher owns sessions it has already claimed."""
    return store.update_waiter(session_id, expected_status='waiting', status='cancelled')


def _launch(store, waiter, launcher, success_status):
    sid, claimed_status = waiter['session_id'], waiter['status']
    try:
        result = launcher(waiter)
        if result is False or (isinstance(result, dict) and result.get('ok') is False):
            message = result.get('error') if isinstance(result, dict) else None
            raise WorktreeError(message or '会话启动未成功')
    except Exception as exc:
        return store.update_waiter(
            sid, expected_status=claimed_status, status='failed', error_message=str(exc),
        )
    if success_status == claimed_status:
        return waiter
    return store.update_waiter(sid, expected_status=claimed_status, status=success_status)


def promote_waiter_to_worktree(store, session_id, launcher):
    """Give the launcher a promoted row so it can create the checkout and start the session."""
    waiter = store.update_waiter(
        session_id, expected_status='waiting', status='promoted', started_at=time.time(),
    )
    if waiter is None:
        return None
    return _launch(store, waiter, launcher, 'promoted')


def _available(store, waiter, active_main_sessions_fn):
    sid = waiter['session_id']
    try:
        active = list(active_main_sessions_fn(waiter['repo_root']) or ())
    except Exception as exc:
        # An observation failure is retryable and must not hold up other repos.
        store.update_waiter(
            sid, expected_status='dispatching', status='waiting', started_at=None,
            error_message=str(exc),
        )
        return False
    if active:
        store.update_waiter(
            sid, expected_status='dispatching', status='waiting', started_at=None,
            waiting_for=active, error_message=None,
        )
        return False
    return True


def dispatch_ready_waiters(store, *, active_main_sessions_fn, launcher):
    """Try one FIFO waiter per repository.

    Both callbacks run outside SQLite transactions. The activity callback
    returns an iterable of board sessions or IDs. The launcher receives the
    claimed row with its decoded payload and dirty warning. Before returning
    success it must publish the new session to the activity callback.
    Interrupted launches are marked failed and are not retried automatically.
    """
    outcomes = []
    roots = dict.fromkeys(row['repo_root'] for row in store.list_waiters(status='waiting'))
    for root in roots:
        waiter = store.claim_waiter(root)
        if waiter is None:
            continue
        sid = waiter['session_id']
        try:
            if not _available(store, waiter, active_main_sessions_fn):
                continue
            dirt = dirty_files(root)
            if not _available(store, waiter, active_main_sessions_fn):
                continue
            warning = f'主目录仍有 {len(dirt)} 个文件存在未提交改动，请核对前一会话的变更。' if dirt else None
            waiter = store.update_waiter(
                sid, expected_status='dispatching', dirty_warning=warning, waiting_for=[], error_message=None,
            )
            outcome = _launch(store, waiter, launcher, 'dispatched') if waiter is not None else None
        except WorktreeError as exc:
            outcome = store.update_waiter(
                sid, expected_status='dispatching', status='failed', error_message=str(exc),
            )
        except BaseException as exc:
            message = f'{_INTERRUPTED_LAUNCH}：{exc}' if str(exc) else _INTERRUPTED_LAUNCH
            store.update_waiter(sid, expected_status='dispatching', status='failed', error_message=message)
            raise
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes
