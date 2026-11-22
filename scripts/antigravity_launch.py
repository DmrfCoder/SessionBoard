"""Antigravity CLI (`agy`) path resolution and legacy launch status helpers.

New Antigravity sessions now launch via App Sidecar (`agentapi`) or
`AcpTurnRunner` / `CliTurnRunner`; the retired screen-based `launch()` helper
was removed as part of G14.
"""
import os
from pathlib import Path
import shutil

from claude_launch import startup_screen


def resolve_agy():
    found = shutil.which('agy')
    if found and os.access(found, os.X_OK):
        return found
    for candidate in (Path.home() / '.local/bin/agy', Path('/usr/local/bin/agy')):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def screen_name(launch_id):
    return 'sb-agy-' + str(launch_id)[:8]


def board_launched(launch_id, log_dir):
    return isinstance(launch_id, str) and bool(launch_id) and (Path(log_dir) / (launch_id + '.screenrc')).is_file()


def launch_terminal(launch_id, log_dir):
    return startup_screen(launch_id, log_dir)
