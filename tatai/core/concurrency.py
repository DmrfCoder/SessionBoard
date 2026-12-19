"""Lane-aware concurrency slot limiters to bound subprocess pools without deadlocking priority work.

Two lanes are supported on every pool:
- ``worker``: background team worker turns, async code reviews, headless background jobs.
  Bounded by each pool's worker ceiling AND by the global worker cap (``TOWER_MAX_CONCURRENT_WORKERS``).
- ``priority``: foreground interactive chats, coordinator turns, mid-turn follow-ups, final gates.
  Never acquires the global worker cap and always has dedicated reserved headroom in each pool so
  saturated background workers can never deadlock or starve foreground/cancellation operations.
"""
from __future__ import annotations

from contextlib import contextmanager
import math
import os
import threading
import time
from typing import Any, Callable, Iterator

LANE_WORKER = 'worker'
LANE_PRIORITY = 'priority'
VALID_LANES = frozenset({LANE_WORKER, LANE_PRIORITY})

DEFAULT_MAX_CODEX_BRIDGES = 6
DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE = 2
DEFAULT_MAX_CODEX_EXEC = 2
DEFAULT_CODEX_EXEC_PRIORITY_RESERVE = 1
DEFAULT_MAX_ANTIGRAVITY_TURNS = 3
DEFAULT_ANTIGRAVITY_PRIORITY_RESERVE = 1
DEFAULT_MAX_CONCURRENT_WORKERS = 5

_CANCEL_POLL_SLICE_SECS = 0.05


class SlotTimeoutError(TimeoutError):
    """Raised when waiting for a concurrency slot exceeds its timeout."""


class SlotCancelledError(InterruptedError):
    """Raised when a caller's cancel/stop event fires while waiting for a slot."""


def _positive_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _optional_positive_env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def normalize_lane(lane: str | None, *, default: str = LANE_WORKER) -> str:
    if lane is None:
        return default
    cleaned = str(lane).strip().lower()
    if cleaned in VALID_LANES:
        return cleaned
    raise ValueError(f'Unsupported concurrency lane: {lane!r}')


def derived_worker_limit(total: int, reserve: int, *, env_override: int | None = None) -> int:
    """Compute a pool's worker limit leaving ``min(reserve, total // 2)`` slots for priority work."""
    total = max(1, int(total))
    if env_override is not None:
        return max(1, min(int(env_override), total))
    effective_reserve = min(max(0, int(reserve)), total // 2)
    return max(1, total - effective_reserve)


class SlotLease:
    """Handle for an acquired concurrency slot; idempotent on release and usable as a context manager."""

    __slots__ = ('_limiter', 'lane', 'wait_ms', '_owner_tid', '_released')

    def __init__(self, limiter: ConcurrencyLaneLimiter, lane: str, wait_ms: float, owner_tid: int):
        self._limiter = limiter
        self.lane = lane
        self.wait_ms = wait_ms
        self._owner_tid = owner_tid
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._limiter._release(self.lane, self._owner_tid)

    def __enter__(self) -> SlotLease:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class ConcurrencyLaneLimiter:
    """Thread-safe, cancellable two-lane concurrency limiter with optional atomic global worker cap."""

    def __init__(
        self,
        name: str,
        *,
        limit_total: int | Callable[[], int],
        limit_worker: int | Callable[[], int] | None = None,
        priority_reserve: int = 1,
        global_worker_limiter: ConcurrencyLaneLimiter | None = None,
        condition: threading.Condition | None = None,
    ):
        self.name = str(name)
        self._limit_total = limit_total
        self._limit_worker = limit_worker
        self._priority_reserve = max(0, int(priority_reserve))
        self._global_worker_limiter = global_worker_limiter
        if condition is not None:
            self._cond = condition
        elif global_worker_limiter is not None:
            self._cond = global_worker_limiter._cond
        else:
            self._cond = threading.Condition()

        self._active_worker = 0
        self._active_priority = 0
        self._queued_worker = 0
        self._queued_priority = 0
        self._total_acquired = 0
        self._total_wait_ms = 0.0
        self._max_wait_ms = 0.0
        self._total_timeouts = 0
        self._total_cancelled = 0
        self._owner_counts: dict[int, int] = {}

    @property
    def condition(self) -> threading.Condition:
        return self._cond

    def _resolve_total_limit(self) -> int:
        raw = self._limit_total() if callable(self._limit_total) else self._limit_total
        return max(1, int(raw))

    def _limits_locked(self) -> tuple[int, int]:
        total = self._resolve_total_limit()
        if self._limit_worker is None:
            worker = derived_worker_limit(total, self._priority_reserve)
        else:
            raw_w = self._limit_worker() if callable(self._limit_worker) else self._limit_worker
            worker = max(1, min(int(raw_w), total))
        return total, worker

    def _can_admit_locked(self, lane: str) -> bool:
        limit_total, limit_worker = self._limits_locked()
        active_total = self._active_worker + self._active_priority
        if active_total >= limit_total:
            return False
        if lane == LANE_PRIORITY:
            return True
        if self._active_worker >= limit_worker:
            return False
        if self._queued_priority > 0 and (active_total + self._queued_priority) >= limit_total:
            return False
        return True

    def _claim_locked(self, lane: str, owner_tid: int) -> None:
        if lane == LANE_PRIORITY:
            self._active_priority += 1
        else:
            self._active_worker += 1
        self._total_acquired += 1
        self._owner_counts[owner_tid] = self._owner_counts.get(owner_tid, 0) + 1

    def _record_wait_locked(self, wait_ms: float) -> None:
        if wait_ms <= 0.0:
            return
        self._total_wait_ms += wait_ms
        if wait_ms > self._max_wait_ms:
            self._max_wait_ms = wait_ms

    def _release_locked(self, lane: str, owner_tid: int) -> None:
        if lane == LANE_PRIORITY:
            self._active_priority = max(0, self._active_priority - 1)
        else:
            self._active_worker = max(0, self._active_worker - 1)
        prev = self._owner_counts.get(owner_tid, 0)
        if prev <= 1:
            self._owner_counts.pop(owner_tid, None)
        else:
            self._owner_counts[owner_tid] = prev - 1

    def _release(self, lane: str, owner_tid: int) -> None:
        with self._cond:
            self._release_locked(lane, owner_tid)
            if lane == LANE_WORKER and self._global_worker_limiter is not None:
                self._global_worker_limiter._release_locked(LANE_WORKER, owner_tid)
            self._cond.notify_all()

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def held_by_current_thread(self) -> bool:
        tid = threading.get_ident()
        with self._cond:
            return self._owner_counts.get(tid, 0) > 0

    def acquire(
        self,
        lane: str = LANE_WORKER,
        *,
        cancel_event: threading.Event | None = None,
        stop_event: threading.Event | None = None,
        timeout: float | None = None,
    ) -> SlotLease:
        lane_name = normalize_lane(lane)
        cancel_ev = cancel_event if cancel_event is not None else stop_event
        if timeout is not None and (not isinstance(timeout, (int, float)) or not math.isfinite(timeout)):
            timeout = None
        deadline = None if timeout is None else (time.monotonic() + float(timeout))
        owner_tid = threading.get_ident()
        parent = self._global_worker_limiter if lane_name == LANE_WORKER else None

        with self._cond:
            if cancel_ev is not None and cancel_ev.is_set():
                self._total_cancelled += 1
                raise SlotCancelledError(f'{self.name} 槽位等待已取消')

            can_now = self._can_admit_locked(lane_name) and (
                parent is None or parent._can_admit_locked(LANE_WORKER)
            )
            if can_now:
                self._claim_locked(lane_name, owner_tid)
                if parent is not None:
                    parent._claim_locked(LANE_WORKER, owner_tid)
                return SlotLease(self, lane_name, 0.0, owner_tid)

            if timeout is not None and timeout <= 0:
                self._total_timeouts += 1
                raise SlotTimeoutError(f'{self.name} 并发已满，未能获取槽位')

            started = time.monotonic()
            if lane_name == LANE_PRIORITY:
                self._queued_priority += 1
            else:
                self._queued_worker += 1
                if parent is not None:
                    parent._queued_worker += 1
            try:
                while True:
                    if cancel_ev is not None and cancel_ev.is_set():
                        wait_ms = (time.monotonic() - started) * 1000.0
                        self._record_wait_locked(wait_ms)
                        self._total_cancelled += 1
                        if parent is not None:
                            parent._record_wait_locked(wait_ms)
                            parent._total_cancelled += 1
                        raise SlotCancelledError(f'{self.name} 槽位等待已取消')

                    can_admit = self._can_admit_locked(lane_name) and (
                        parent is None or parent._can_admit_locked(LANE_WORKER)
                    )
                    if can_admit:
                        wait_ms = (time.monotonic() - started) * 1000.0
                        self._record_wait_locked(wait_ms)
                        self._claim_locked(lane_name, owner_tid)
                        if parent is not None:
                            parent._record_wait_locked(wait_ms)
                            parent._claim_locked(LANE_WORKER, owner_tid)
                        return SlotLease(self, lane_name, wait_ms, owner_tid)

                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            wait_ms = (time.monotonic() - started) * 1000.0
                            self._record_wait_locked(wait_ms)
                            self._total_timeouts += 1
                            if parent is not None:
                                parent._record_wait_locked(wait_ms)
                                parent._total_timeouts += 1
                            raise SlotTimeoutError(
                                f'{self.name} 并发已满，排队等待超过 {timeout:g} 秒'
                            )
                        wait_slice = min(remaining, _CANCEL_POLL_SLICE_SECS) if cancel_ev is not None else remaining
                    else:
                        wait_slice = _CANCEL_POLL_SLICE_SECS if cancel_ev is not None else None

                    self._cond.wait(timeout=wait_slice)
            finally:
                if lane_name == LANE_PRIORITY:
                    self._queued_priority = max(0, self._queued_priority - 1)
                else:
                    self._queued_worker = max(0, self._queued_worker - 1)
                    if parent is not None:
                        parent._queued_worker = max(0, parent._queued_worker - 1)
                self._cond.notify_all()

    @contextmanager
    def slot(
        self,
        lane: str = LANE_WORKER,
        *,
        cancel_event: threading.Event | None = None,
        stop_event: threading.Event | None = None,
        timeout: float | None = None,
    ) -> Iterator[SlotLease]:
        lease = self.acquire(
            lane=lane,
            cancel_event=cancel_event,
            stop_event=stop_event,
            timeout=timeout,
        )
        try:
            yield lease
        finally:
            lease.release()

    def stats(self) -> dict[str, Any]:
        with self._cond:
            limit_total, limit_worker = self._limits_locked()
            return {
                'active_worker': self._active_worker,
                'active_priority': self._active_priority,
                'active_total': self._active_worker + self._active_priority,
                'queued': self._queued_worker + self._queued_priority,
                'queued_worker': self._queued_worker,
                'queued_priority': self._queued_priority,
                'limit_worker': limit_worker,
                'limit_total': limit_total,
                'total_acquired': self._total_acquired,
                'total_wait_ms': round(self._total_wait_ms, 2),
                'max_wait_ms': round(self._max_wait_ms, 2),
                'total_timeouts': self._total_timeouts,
                'total_cancelled': self._total_cancelled,
            }

    def reset_stats(self) -> None:
        with self._cond:
            self._total_acquired = 0
            self._total_wait_ms = 0.0
            self._max_wait_ms = 0.0
            self._total_timeouts = 0
            self._total_cancelled = 0


# Shared condition for all built-in process pools so worker admission against both
# a per-pool limit and the global worker cap is strictly atomic and deadlock-free.
_SHARED_POOL_CONDITION = threading.Condition()


def _global_worker_limit() -> int:
    return _positive_env_int('TOWER_MAX_CONCURRENT_WORKERS', DEFAULT_MAX_CONCURRENT_WORKERS)


def _codex_bridge_total_limit() -> int:
    return _positive_env_int('TOWER_MAX_CODEX_BRIDGES', DEFAULT_MAX_CODEX_BRIDGES)


def _codex_bridge_worker_limit() -> int:
    total = _codex_bridge_total_limit()
    return derived_worker_limit(
        total,
        DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE,
        env_override=_optional_positive_env_int('TOWER_MAX_CODEX_BRIDGE_WORKERS'),
    )


def _codex_exec_total_limit() -> int:
    return _positive_env_int('TOWER_MAX_CODEX_EXEC', DEFAULT_MAX_CODEX_EXEC)


def _codex_exec_worker_limit() -> int:
    total = _codex_exec_total_limit()
    return derived_worker_limit(
        total,
        DEFAULT_CODEX_EXEC_PRIORITY_RESERVE,
        env_override=_optional_positive_env_int('TOWER_MAX_CODEX_EXEC_WORKERS'),
    )


def _antigravity_total_limit() -> int:
    return _positive_env_int('TOWER_MAX_ANTIGRAVITY_TURNS', DEFAULT_MAX_ANTIGRAVITY_TURNS)


def _antigravity_worker_limit() -> int:
    total = _antigravity_total_limit()
    return derived_worker_limit(
        total,
        DEFAULT_ANTIGRAVITY_PRIORITY_RESERVE,
        env_override=_optional_positive_env_int('TOWER_MAX_ANTIGRAVITY_WORKERS'),
    )


_GLOBAL_WORKER_LIMITER = ConcurrencyLaneLimiter(
    'global_worker',
    limit_total=_global_worker_limit,
    limit_worker=_global_worker_limit,
    priority_reserve=0,
    condition=_SHARED_POOL_CONDITION,
)

_CODEX_BRIDGE_LIMITER = ConcurrencyLaneLimiter(
    'codex_bridge',
    limit_total=_codex_bridge_total_limit,
    limit_worker=_codex_bridge_worker_limit,
    priority_reserve=DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE,
    global_worker_limiter=_GLOBAL_WORKER_LIMITER,
    condition=_SHARED_POOL_CONDITION,
)

_CODEX_EXEC_LIMITER = ConcurrencyLaneLimiter(
    'codex_exec',
    limit_total=_codex_exec_total_limit,
    limit_worker=_codex_exec_worker_limit,
    priority_reserve=DEFAULT_CODEX_EXEC_PRIORITY_RESERVE,
    global_worker_limiter=_GLOBAL_WORKER_LIMITER,
    condition=_SHARED_POOL_CONDITION,
)

_ANTIGRAVITY_LIMITER = ConcurrencyLaneLimiter(
    'antigravity',
    limit_total=_antigravity_total_limit,
    limit_worker=_antigravity_worker_limit,
    priority_reserve=DEFAULT_ANTIGRAVITY_PRIORITY_RESERVE,
    global_worker_limiter=_GLOBAL_WORKER_LIMITER,
    condition=_SHARED_POOL_CONDITION,
)

_POOLS: dict[str, ConcurrencyLaneLimiter] = {
    'codex_bridge': _CODEX_BRIDGE_LIMITER,
    'codex_exec': _CODEX_EXEC_LIMITER,
    'antigravity': _ANTIGRAVITY_LIMITER,
    'global_worker': _GLOBAL_WORKER_LIMITER,
}


def get_limiter(pool: str) -> ConcurrencyLaneLimiter:
    limiter = _POOLS.get(pool)
    if limiter is None:
        raise KeyError(f'Unknown concurrency pool: {pool!r}')
    return limiter


def codex_bridge_limiter() -> ConcurrencyLaneLimiter:
    return _CODEX_BRIDGE_LIMITER


def codex_exec_limiter() -> ConcurrencyLaneLimiter:
    return _CODEX_EXEC_LIMITER


def antigravity_limiter() -> ConcurrencyLaneLimiter:
    return _ANTIGRAVITY_LIMITER


def global_worker_limiter() -> ConcurrencyLaneLimiter:
    return _GLOBAL_WORKER_LIMITER


def acquire_slot(
    pool: str,
    *,
    lane: str = LANE_WORKER,
    cancel_event: threading.Event | None = None,
    stop_event: threading.Event | None = None,
    timeout: float | None = None,
) -> SlotLease:
    return get_limiter(pool).acquire(
        lane=lane,
        cancel_event=cancel_event,
        stop_event=stop_event,
        timeout=timeout,
    )


def slot(
    pool: str,
    *,
    lane: str = LANE_WORKER,
    cancel_event: threading.Event | None = None,
    stop_event: threading.Event | None = None,
    timeout: float | None = None,
):
    return get_limiter(pool).slot(
        lane=lane,
        cancel_event=cancel_event,
        stop_event=stop_event,
        timeout=timeout,
    )


def notify_all() -> None:
    """Wake all threads waiting on any built-in concurrency pool."""
    with _SHARED_POOL_CONDITION:
        _SHARED_POOL_CONDITION.notify_all()


def concurrency_runtime_stats() -> dict[str, dict[str, Any]]:
    """Read-only runtime snapshot of all concurrency pools for /api/runtime-metrics."""
    return {name: limiter.stats() for name, limiter in _POOLS.items()}


def reset_runtime_stats() -> None:
    """Reset cumulative counters on all built-in pools (for isolated tests)."""
    for limiter in _POOLS.values():
        limiter.reset_stats()
