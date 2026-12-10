"""Saving the board's observed sessions after its in-memory state changed (best effort)."""
import sqlite3


def persist_observed(board, *, immediate=False):
    if not immediate and getattr(board, '_observed_async_enabled', False):
        schedule = getattr(board, 'schedule_observed_save', None)
        if callable(schedule):
            try:
                schedule()
                return
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                print('SessionBoard metadata save failed: ' + str(exc)[:200], file=__import__('sys').stderr)
                return
    save = getattr(board, 'save_observed_sessions', None)
    if save is not None:
        try:
            save()
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            print('SessionBoard metadata save failed: ' + str(exc)[:200], file=__import__('sys').stderr)
