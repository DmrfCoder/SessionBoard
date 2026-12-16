"""Low-frequency copytruncate maintenance; never follow log symlinks."""
import os
from pathlib import Path
import stat
import threading

LOG_NAMES = ('server.log', 'companion.log', 'watcher.log', 'metadata.log',
             'feishu-bridge.log', 'service-control.log', 'menubar.log')
_ROTATE_LOCK = threading.Lock()


def _safe_open(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise OSError('not an owned regular log')
    return fd


def rotate_logs_in_dir(data_dir, *, max_bytes=10 * 1024 * 1024, backup_count=2, log_names=LOG_NAMES):
    if max_bytes < 0 or backup_count < 0:
        raise ValueError('negative rotation limit')
    rotated = []
    directory = Path(data_dir)
    if directory.is_symlink():
        return rotated
    with _ROTATE_LOCK:
        for name in log_names:
            if Path(name).name != name:
                continue
            source = directory / name
            try:
                with os.fdopen(_safe_open(source, os.O_RDWR), 'r+b') as stream:
                    info = os.fstat(stream.fileno())
                    if info.st_size <= max_bytes:
                        continue
                    # Validate every existing backup before modifying any of them.
                    for i in range(1, backup_count + 1):
                        target = directory / f'{name}.{i}'
                        try:
                            os.close(_safe_open(target, os.O_RDONLY))
                        except FileNotFoundError:
                            pass
                    for i in range(backup_count, 1, -1):
                        previous = directory / f'{name}.{i-1}'
                        if previous.exists():
                            os.replace(previous, directory / f'{name}.{i}')
                    if backup_count:
                        target = directory / f'{name}.1'
                        with os.fdopen(_safe_open(target, os.O_WRONLY | os.O_CREAT), 'wb') as backup:
                            backup.truncate(0)
                            remaining = info.st_size
                            while remaining:
                                chunk = stream.read(min(1024 * 1024, remaining))
                                if not chunk:
                                    break
                                backup.write(chunk)
                                remaining -= len(chunk)
                            backup.flush()
                    # Preserve the inode held by redirected append writers.
                    stream.truncate(0)
                    rotated.append(name)
            except OSError:
                continue
    return rotated


class LogMaintenance:
    def __init__(self, data_dir, interval=600):
        self.data_dir = data_dir
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        rotate_logs_in_dir(self.data_dir)
        def run():
            while not self.stop_event.wait(self.interval):
                rotate_logs_in_dir(self.data_dir)
        self.thread = threading.Thread(target=run, name='board-log-maintenance', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
