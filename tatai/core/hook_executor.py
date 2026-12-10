"""Bounded per-session FIFO post-response executor for non-blocking Hook I/O."""
from collections import defaultdict, deque
import sys
import threading
import time


class HookPostResponseExecutor:
    """Execute post-response hook work off the HTTP response thread with per-session FIFO ordering."""

    def __init__(self, max_workers=2, max_queued=2048):
        self._max_workers = max(1, int(max_workers))
        self._max_queued = max(1, int(max_queued))
        self._cond = threading.Condition()
        self._queues = defaultdict(deque)
        self._ready_keys = deque()
        self._ready_set = set()
        self._running_keys = set()
        self._queued_count = 0
        self._active_count = 0
        self._running = False
        self._stopping = False
        self._workers = []
        self._last_overflow_log = 0.0

    @property
    def running(self):
        with self._cond:
            return self._running and not self._stopping

    def start(self):
        """Start worker threads (idempotent)."""
        with self._cond:
            if self._running and not self._stopping:
                return
            self._stopping = False
            self._running = True
            self._workers = [w for w in self._workers if w.is_alive()]
            needed = self._max_workers - len(self._workers)
            for idx in range(needed):
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f'hook-post-io-{idx}',
                    daemon=True,
                )
                self._workers.append(worker)
                worker.start()
            self._cond.notify_all()

    def submit(self, key, fn):
        """Queue `fn` under per-session `key`, falling back to inline execution if stopped or full."""
        session_key = str(key) if key else '__global__'
        run_inline = False
        overflowed = False
        with self._cond:
            if not self._running or self._stopping:
                run_inline = True
            elif self._queued_count >= self._max_queued:
                run_inline = True
                overflowed = True
                now = time.monotonic()
                if now - self._last_overflow_log >= 10.0:
                    self._last_overflow_log = now
                    print(
                        f'SessionBoard hook post-response queue full ({self._queued_count}/{self._max_queued}); running inline',
                        file=sys.stderr,
                    )
            else:
                self._queues[session_key].append(fn)
                self._queued_count += 1
                if session_key not in self._running_keys and session_key not in self._ready_set:
                    self._ready_keys.append(session_key)
                    self._ready_set.add(session_key)
                self._cond.notify()
        if run_inline:
            try:
                fn()
            except Exception as exc:
                label = 'overflow inline' if overflowed else 'inline'
                print(f'SessionBoard hook post-response ({label}) failed: {str(exc)[:200]}', file=sys.stderr)

    def drain(self, timeout=5.0):
        """Wait until all queued and active tasks finish, or return False on timeout."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._queued_count > 0 or self._active_count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def stop(self, timeout=5.0):
        """Drain queued work and stop worker threads."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            workers = list(self._workers)
        drained = self.drain(timeout=max(0.0, deadline - time.monotonic()))
        with self._cond:
            self._running = False
            self._cond.notify_all()
        for worker in workers:
            if worker.is_alive() and worker is not threading.current_thread():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._cond:
            self._workers = [w for w in self._workers if w.is_alive()]
        return drained

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._ready_keys:
                    if self._stopping and self._queued_count == 0:
                        return
                    self._cond.wait()
                session_key = self._ready_keys.popleft()
                self._ready_set.discard(session_key)
                queue = self._queues.get(session_key)
                if not queue:
                    self._queues.pop(session_key, None)
                    continue
                fn = queue.popleft()
                self._queued_count -= 1
                self._running_keys.add(session_key)
                self._active_count += 1
            try:
                fn()
            except Exception as exc:
                print('SessionBoard hook post-response failed: ' + str(exc)[:200], file=sys.stderr)
            finally:
                with self._cond:
                    self._running_keys.discard(session_key)
                    self._active_count -= 1
                    queue = self._queues.get(session_key)
                    if queue:
                        if session_key not in self._ready_set:
                            self._ready_keys.append(session_key)
                            self._ready_set.add(session_key)
                    else:
                        self._queues.pop(session_key, None)
                    self._cond.notify_all()
