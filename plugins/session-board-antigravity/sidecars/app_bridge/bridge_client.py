#!/usr/bin/env python3
"""Stable Antigravity Sidecar shim: supervise this installation's current runtime worker.

Never crash-loops when SessionBoard is uninstalled or mid-upgrade, and smoothly
reloads `scripts/antigravity_app_sidecar.py` whenever `runtime-location.json`
switches to a newer immutable release under `DATA/runtime/releases`.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

IDLE_SLEEP = 5.0
POLL_INTERVAL = 2.0
EXIT_BACKOFF = 2.0


def data_dir():
    return Path(os.environ.get('BOARD_DATA_DIR') or Path.home() / '.codex/session-board-ui')


def resolve_runtime(data):
    """Return `(root, worker_script)` for a valid installed release, or None."""
    try:
        if (data / 'service-disabled.json').is_file():
            return None
        location = json.loads((data / 'runtime-location.json').read_text(encoding='utf-8'))
        if not isinstance(location, dict) or not isinstance(location.get('root'), str):
            return None
        root = Path(location['root']).resolve()
        releases = (data / 'runtime/releases').resolve()
        if releases not in root.parents:
            return None
        worker = root / 'scripts/antigravity_app_sidecar.py'
        if worker.is_symlink() or not worker.is_file():
            return None
        return root, worker
    except (OSError, ValueError, TypeError):
        return None


def _terminate(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    deadline = time.monotonic() + 2.0
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass


def main():
    child = None

    def _on_signal(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGHUP, _on_signal)

    try:
        while True:
            data = data_dir()
            resolved = resolve_runtime(data)
            if resolved is None:
                time.sleep(IDLE_SLEEP)
                continue
            root, worker = resolved
            env = dict(os.environ)
            env['BOARD_DATA_DIR'] = str(data)
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            try:
                child = subprocess.Popen([sys.executable, '-B', str(worker)], env=env)
            except OSError:
                child = None
                time.sleep(IDLE_SLEEP)
                continue

            switched = False
            while True:
                try:
                    child.wait(timeout=POLL_INTERVAL)
                    break
                except subprocess.TimeoutExpired:
                    pass
                current = resolve_runtime(data)
                if current is None or current[0] != root:
                    _terminate(child)
                    switched = current is not None
                    break

            child = None
            if not switched:
                time.sleep(EXIT_BACKOFF)
    except SystemExit:
        return 0
    finally:
        _terminate(child)


if __name__ == '__main__':
    sys.exit(main())
