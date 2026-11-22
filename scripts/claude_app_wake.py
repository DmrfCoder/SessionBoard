"""Let the Claude App pick up a queued board follow-up for an idle session.

A Claude App session only runs a Claude Code process while the App has it
open; after the App restarts (or the session's process ends) nothing listens
for board follow-ups any more. Opening the session through the App's own
`claude://code/continue?session=local_…` link makes the App start that
session's process again, and its SessionStart Hook re-arms the board receiver,
which then takes the queued follow-up. The App keeps running the original
session; the board never starts a Claude process of its own.

`open -g` hands the link to the App without bringing it to the front.
"""
import os
import re
import subprocess
import sys

LOCAL_ID_RE = re.compile(r'^local_[A-Za-z0-9-]{1,64}$')
APP_PATH = '/Applications/Claude.app'
GRACE = 3            # a live receiver claims within one poll; give it that long first
RETRY_AFTER = 120    # the App normally starts the session within seconds
MAX_ATTEMPTS = 2
HANDOFF_AFTER = 240  # a session the board cannot reopen gets this long before a new one takes over


def app_link(local_id):
    if not isinstance(local_id, str) or not LOCAL_ID_RE.fullmatch(local_id):
        return None
    return 'claude://code/continue?session=' + local_id


def available(platform=None, app_path=APP_PATH):
    return (platform or sys.platform) == 'darwin' and os.path.isdir(app_path)


def due(task, request, *, receiver, now, attempt=None):
    """Whether to ask the App to reopen this session for its queued request now.

    `attempt` is this request's earlier wake record: {'count', 'at'} or None.
    """
    if not task or task.get('provider') != 'claude' or not app_link(task.get('desktop_local_id')):
        return False
    if receiver or task.get('status') == 'running' or task.get('archived'):
        return False  # a live receiver or the running turn's Stop Hook delivers it
    if not request or request.get('state') != 'queued' or now - request.get('created_at', now) < GRACE:
        return False
    if attempt and (attempt['count'] >= MAX_ATTEMPTS or now - attempt['at'] < RETRY_AFTER):
        return False
    return True


def exhausted(attempt, now):
    return bool(attempt) and attempt['count'] >= MAX_ATTEMPTS and now - attempt['at'] >= RETRY_AFTER


def open_session(local_id, run=subprocess.run):
    link = app_link(local_id)
    if not link:
        return False
    result = run(['/usr/bin/open', '-g', link], capture_output=True, timeout=10)
    return result.returncode == 0


def handoff_due(task, request, *, receiver, now, attempt=None, wakeable=True):
    """Whether the original session is out of reach, so a new session should answer this follow-up.

    Reachable means a live receiver or a running turn (whose Stop Hook delivers). An App
    session counts as gone once both App wakes failed; one the board cannot reopen (a
    terminal that was closed, an expired receiver) after HANDOFF_AFTER seconds.
    """
    if not task or task.get('provider') != 'claude' or task.get('archived'):
        return False
    if receiver or task.get('status') == 'running' or not request or request.get('state') != 'queued':
        return False
    if wakeable and app_link(task.get('desktop_local_id')):
        return exhausted(attempt, now)
    return now - request.get('created_at', now) >= HANDOFF_AFTER
