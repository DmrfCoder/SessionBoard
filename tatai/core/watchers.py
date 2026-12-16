"""Background watchers that span hosts.

Host-specific sync logic lives in `tatai.hosts.<host>.watch` (plan section 3.2,
C1); this layer-5 module invokes the host sync and starts cross-host follow-up
dispatch threads whenever a host reports queued follow-ups are ready to run.
"""
import threading
import time

from tatai import paths
from tatai.core.dispatch import dispatch_ready_cli_followups
from tatai.hosts.antigravity.watch import sync_antigravity_sessions as _sync_antigravity_host_sessions


def sync_antigravity_sessions(board, gemini_home=None):
    """Sync Antigravity sessions and dispatch any newly-unblocked queued follow-ups."""
    changed, dispatch_queued = _sync_antigravity_host_sessions(board, gemini_home=gemini_home)
    if dispatch_queued:
        threading.Thread(target=dispatch_ready_cli_followups, args=(board,), daemon=True).start()
    return changed


def _antigravity_poll_interval(board, changed, idle_ticks):
    with board.lock:
        active = any(
            task.get('provider') == 'antigravity' and (
                task.get('status') in ('running', 'launching') or task.get('status_pending')
                or bool(board.followups.get(sid))
            ) for sid, task in board.sessions.items()
        )
    idle_ticks = 0 if changed or active else idle_ticks + 1
    return min(6.0, max(2.0, idle_ticks * 2.0)), idle_ticks


def refresh_antigravity_metadata(board):
    idle_ticks = 0
    while True:
        changed = False
        try:
            changed = sync_antigravity_sessions(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'metadata.log').open('a') as output:
                output.write(f'{time.time():.0f} antigravity: {type(exc).__name__}: {exc}\n')
        delay, idle_ticks = _antigravity_poll_interval(board, changed, idle_ticks)
        time.sleep(delay)
