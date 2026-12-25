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
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator

_LOG = logging.getLogger(__name__)

LANE_WORKER = 'worker'
LANE_PRIORITY = 'priority'
VALID_LANES = frozenset({LANE_WORKER, LANE_PRIORITY})

DEFAULT_MAX_CODEX_BRIDGES = 12
MIN_CODEX_BRIDGES_SETTING = 2
MAX_CODEX_BRIDGES_SETTING = 32
DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE = 2
CODEX_PROVIDER_BUCKETS = ('aiden', 'ark', 'official')
DEFAULT_MAX_CODEX_EXEC = 2
DEFAULT_CODEX_EXEC_PRIORITY_RESERVE = 1
DEFAULT_MAX_ANTIGRAVITY_TURNS = 12
MIN_ANTIGRAVITY_TURNS_SETTING = 2
MAX_ANTIGRAVITY_TURNS_SETTING = 24
DEFAULT_ANTIGRAVITY_PRIORITY_RESERVE = 2
DEFAULT_MAX_CONCURRENT_WORKERS = 10

CONCURRENCY_SETTINGS_KV_KEY = 'concurrency_settings'

_CANCEL_POLL_SLICE_SECS = 0.05
_PROGRESS_POLL_SLICE_SECS = 0.5
_RESOURCE_SAMPLE_TTL_SECS = 3.0
_RATE_LIMIT_COOLDOWN_SECS = 90.0
_VM_STAT_PAGE_RE = re.compile(r'page size of (\d+) bytes')
_VM_STAT_COUNT_RE = re.compile(r'^Pages\s+([^:]+):\s+(\d+)\.', re.MULTILINE)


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

    __slots__ = ('_limiter', 'lane', 'wait_ms', '_owner_tid', '_extra_limiters', '_released')

    def __init__(
        self,
        limiter: ConcurrencyLaneLimiter,
        lane: str,
        wait_ms: float,
        owner_tid: int,
        extra_limiters: tuple[ConcurrencyLaneLimiter, ...] = (),
    ):
        self._limiter = limiter
        self.lane = lane
        self.wait_ms = wait_ms
        self._owner_tid = owner_tid
        self._extra_limiters = extra_limiters
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._limiter._release(self.lane, self._owner_tid, extra_limiters=self._extra_limiters)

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
        self._last_progress_at = time.monotonic()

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
        self._last_progress_at = time.monotonic()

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
        self._last_progress_at = time.monotonic()

    def _release(
        self,
        lane: str,
        owner_tid: int,
        *,
        extra_limiters: tuple[ConcurrencyLaneLimiter, ...] = (),
    ) -> None:
        with self._cond:
            self._release_locked(lane, owner_tid)
            if lane == LANE_WORKER and self._global_worker_limiter is not None:
                self._global_worker_limiter._release_locked(LANE_WORKER, owner_tid)
            for extra in extra_limiters:
                extra._release_locked(lane, owner_tid)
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
        progress_aware: bool = False,
        activity_probe: Callable[[], float | None] | None = None,
        max_total_wait: float | None = 3600.0,
        on_wait: Callable[[dict[str, Any]], None] | None = None,
        extra_limiters: tuple[ConcurrencyLaneLimiter, ...] = (),
    ) -> SlotLease:
        lane_name = normalize_lane(lane)
        cancel_ev = cancel_event if cancel_event is not None else stop_event
        if timeout is not None and (not isinstance(timeout, (int, float)) or not math.isfinite(timeout)):
            timeout = None
        if max_total_wait is not None and (not isinstance(max_total_wait, (int, float)) or not math.isfinite(max_total_wait)):
            max_total_wait = None
        now_start = time.monotonic()
        deadline = None if timeout is None else (now_start + float(timeout))
        hard_deadline = None if (not progress_aware or max_total_wait is None) else (now_start + float(max_total_wait))
        owner_tid = threading.get_ident()
        parent = self._global_worker_limiter if lane_name == LANE_WORKER else None
        extras = tuple(lim for lim in (extra_limiters or ()) if lim is not None and lim is not self)
        for extra in extras:
            if extra._cond is not self._cond:
                raise ValueError('extra_limiters must share the same threading.Condition')

        def _probe_progress_locked() -> float:
            ts = max(self._last_progress_at, parent._last_progress_at if parent is not None else 0.0)
            for extra in extras:
                if extra._last_progress_at > ts:
                    ts = extra._last_progress_at
            if callable(activity_probe):
                try:
                    probed = activity_probe()
                    if isinstance(probed, (int, float)) and math.isfinite(probed) and probed > ts:
                        ts = float(probed)
                except Exception:
                    pass
            return ts

        with self._cond:
            if cancel_ev is not None and cancel_ev.is_set():
                self._total_cancelled += 1
                raise SlotCancelledError(f'{self.name} 槽位等待已取消')

            can_now = (
                self._can_admit_locked(lane_name)
                and (parent is None or parent._can_admit_locked(LANE_WORKER))
                and all(extra._can_admit_locked(lane_name) for extra in extras)
            )
            if can_now:
                self._claim_locked(lane_name, owner_tid)
                if parent is not None:
                    parent._claim_locked(LANE_WORKER, owner_tid)
                for extra in extras:
                    extra._claim_locked(lane_name, owner_tid)
                return SlotLease(self, lane_name, 0.0, owner_tid, extra_limiters=extras)

            if timeout is not None and timeout <= 0:
                self._total_timeouts += 1
                raise SlotTimeoutError(f'{self.name} 并发已满，未能获取槽位')

            started = time.monotonic()
            last_seen_progress = _probe_progress_locked() if progress_aware else 0.0
            if lane_name == LANE_PRIORITY:
                self._queued_priority += 1
                for extra in extras:
                    extra._queued_priority += 1
            else:
                self._queued_worker += 1
                if parent is not None:
                    parent._queued_worker += 1
                for extra in extras:
                    extra._queued_worker += 1
            try:
                if callable(on_wait):
                    wait_stats = self._stats_locked()
                    # UI callbacks may take other locks; never call them under the pool lock.
                    self._cond.release()
                    try:
                        try:
                            on_wait(wait_stats)
                        except Exception:
                            pass
                    finally:
                        self._cond.acquire()
                while True:
                    if cancel_ev is not None and cancel_ev.is_set():
                        wait_ms = (time.monotonic() - started) * 1000.0
                        self._record_wait_locked(wait_ms)
                        self._total_cancelled += 1
                        if parent is not None:
                            parent._record_wait_locked(wait_ms)
                            parent._total_cancelled += 1
                        for extra in extras:
                            extra._record_wait_locked(wait_ms)
                            extra._total_cancelled += 1
                        raise SlotCancelledError(f'{self.name} 槽位等待已取消')

                    can_admit = (
                        self._can_admit_locked(lane_name)
                        and (parent is None or parent._can_admit_locked(LANE_WORKER))
                        and all(extra._can_admit_locked(lane_name) for extra in extras)
                    )
                    if can_admit:
                        wait_ms = (time.monotonic() - started) * 1000.0
                        self._record_wait_locked(wait_ms)
                        self._claim_locked(lane_name, owner_tid)
                        if parent is not None:
                            parent._record_wait_locked(wait_ms)
                            parent._claim_locked(LANE_WORKER, owner_tid)
                        for extra in extras:
                            extra._record_wait_locked(wait_ms)
                            extra._claim_locked(lane_name, owner_tid)
                        return SlotLease(self, lane_name, wait_ms, owner_tid, extra_limiters=extras)

                    now_m = time.monotonic()
                    if progress_aware and deadline is not None:
                        cur_progress = _probe_progress_locked()
                        if cur_progress > last_seen_progress:
                            last_seen_progress = cur_progress
                            deadline = now_m + float(timeout)

                    effective_deadline = deadline
                    if hard_deadline is not None:
                        effective_deadline = hard_deadline if effective_deadline is None else min(effective_deadline, hard_deadline)

                    if effective_deadline is not None:
                        remaining = effective_deadline - now_m
                        if remaining <= 0:
                            wait_ms = (now_m - started) * 1000.0
                            self._record_wait_locked(wait_ms)
                            self._total_timeouts += 1
                            if parent is not None:
                                parent._record_wait_locked(wait_ms)
                                parent._total_timeouts += 1
                            for extra in extras:
                                extra._record_wait_locked(wait_ms)
                                extra._total_timeouts += 1
                            if progress_aware:
                                raise SlotTimeoutError(
                                    f'{self.name} 并发已满，排队等待超过 {timeout:g} 秒且队列长时间无推进'
                                )
                            raise SlotTimeoutError(
                                f'{self.name} 并发已满，排队等待超过 {timeout:g} 秒'
                            )
                        poll_cap = _CANCEL_POLL_SLICE_SECS if cancel_ev is not None else (
                            _PROGRESS_POLL_SLICE_SECS if progress_aware else remaining
                        )
                        wait_slice = min(remaining, poll_cap)
                    else:
                        wait_slice = _CANCEL_POLL_SLICE_SECS if cancel_ev is not None else (
                            _PROGRESS_POLL_SLICE_SECS if progress_aware else None
                        )

                    self._cond.wait(timeout=wait_slice)
            finally:
                if lane_name == LANE_PRIORITY:
                    self._queued_priority = max(0, self._queued_priority - 1)
                    for extra in extras:
                        extra._queued_priority = max(0, extra._queued_priority - 1)
                else:
                    self._queued_worker = max(0, self._queued_worker - 1)
                    if parent is not None:
                        parent._queued_worker = max(0, parent._queued_worker - 1)
                    for extra in extras:
                        extra._queued_worker = max(0, extra._queued_worker - 1)
                self._cond.notify_all()

    @contextmanager
    def slot(
        self,
        lane: str = LANE_WORKER,
        *,
        cancel_event: threading.Event | None = None,
        stop_event: threading.Event | None = None,
        timeout: float | None = None,
        progress_aware: bool = False,
        activity_probe: Callable[[], float | None] | None = None,
        max_total_wait: float | None = 3600.0,
    ) -> Iterator[SlotLease]:
        lease = self.acquire(
            lane=lane,
            cancel_event=cancel_event,
            stop_event=stop_event,
            timeout=timeout,
            progress_aware=progress_aware,
            activity_probe=activity_probe,
            max_total_wait=max_total_wait,
        )
        try:
            yield lease
        finally:
            lease.release()

    def stats(self) -> dict[str, Any]:
        with self._cond:
            return self._stats_locked()

    def _stats_locked(self) -> dict[str, Any]:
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

_SETTINGS_LOCK = threading.Lock()
_SETTINGS_CACHE: dict[str, Any] = {
    'loaded_dir': None,
    'max_codex_bridges': DEFAULT_MAX_CODEX_BRIDGES,
    'max_antigravity_turns': DEFAULT_MAX_ANTIGRAVITY_TURNS,
    'dynamic_enabled': True,
}


def _resolve_settings_data_dir(data_dir=None):
    if data_dir is not None:
        return data_dir
    from tatai import paths
    return paths.DATA_DIR


def _clamp_codex_limit(value: Any, default: int = DEFAULT_MAX_CODEX_BRIDGES) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_CODEX_BRIDGES_SETTING, min(MAX_CODEX_BRIDGES_SETTING, parsed))


def _clamp_antigravity_limit(value: Any, default: int = DEFAULT_MAX_ANTIGRAVITY_TURNS) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_ANTIGRAVITY_TURNS_SETTING, min(MAX_ANTIGRAVITY_TURNS_SETTING, parsed))


def get_concurrency_settings(data_dir=None) -> dict[str, Any]:
    """Read persisted concurrency settings (`max_codex_bridges`, `max_antigravity_turns`, `dynamic_enabled`)."""
    resolved = _resolve_settings_data_dir(data_dir)
    resolved_key = str(resolved) if resolved is not None else None
    with _SETTINGS_LOCK:
        if _SETTINGS_CACHE['loaded_dir'] == resolved_key and resolved_key is not None:
            return {
                'max_codex_bridges': _SETTINGS_CACHE['max_codex_bridges'],
                'max_antigravity_turns': _SETTINGS_CACHE['max_antigravity_turns'],
                'dynamic_enabled': _SETTINGS_CACHE['dynamic_enabled'],
            }
    stored = None
    if resolved is not None:
        try:
            from tatai.storage import stores
            stored = stores.get_kv(resolved, CONCURRENCY_SETTINGS_KV_KEY, None)
        except Exception:
            _LOG.exception('Failed to read persisted concurrency settings')
            stored = None
    max_bridges = DEFAULT_MAX_CODEX_BRIDGES
    max_antigravity = DEFAULT_MAX_ANTIGRAVITY_TURNS
    dynamic_enabled = True
    if isinstance(stored, dict):
        if 'max_codex_bridges' in stored:
            max_bridges = _clamp_codex_limit(stored.get('max_codex_bridges'), DEFAULT_MAX_CODEX_BRIDGES)
        if 'max_antigravity_turns' in stored:
            max_antigravity = _clamp_antigravity_limit(stored.get('max_antigravity_turns'), DEFAULT_MAX_ANTIGRAVITY_TURNS)
        if isinstance(stored.get('dynamic_enabled'), bool):
            dynamic_enabled = stored['dynamic_enabled']
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE['loaded_dir'] = resolved_key
        _SETTINGS_CACHE['max_codex_bridges'] = max_bridges
        _SETTINGS_CACHE['max_antigravity_turns'] = max_antigravity
        _SETTINGS_CACHE['dynamic_enabled'] = dynamic_enabled
        return {
            'max_codex_bridges': max_bridges,
            'max_antigravity_turns': max_antigravity,
            'dynamic_enabled': dynamic_enabled,
        }


def set_concurrency_settings(
    data_dir=None,
    *,
    max_codex_bridges: int | None = None,
    max_antigravity_turns: int | None = None,
    dynamic_enabled: bool | None = None,
) -> dict[str, Any]:
    """Validate, persist, and immediately apply concurrency settings."""
    current = get_concurrency_settings(data_dir)
    next_max = current['max_codex_bridges']
    next_agy = current['max_antigravity_turns']
    next_dyn = current['dynamic_enabled']
    if max_codex_bridges is not None:
        if isinstance(max_codex_bridges, bool):
            raise ValueError('max_codex_bridges must be an integer')
        parsed = int(max_codex_bridges)
        if parsed < MIN_CODEX_BRIDGES_SETTING or parsed > MAX_CODEX_BRIDGES_SETTING:
            raise ValueError(
                f'max_codex_bridges must be between {MIN_CODEX_BRIDGES_SETTING} and {MAX_CODEX_BRIDGES_SETTING}'
            )
        next_max = parsed
    if max_antigravity_turns is not None:
        if isinstance(max_antigravity_turns, bool):
            raise ValueError('max_antigravity_turns must be an integer')
        parsed_agy = int(max_antigravity_turns)
        if parsed_agy < MIN_ANTIGRAVITY_TURNS_SETTING or parsed_agy > MAX_ANTIGRAVITY_TURNS_SETTING:
            raise ValueError(
                f'max_antigravity_turns must be between {MIN_ANTIGRAVITY_TURNS_SETTING} and {MAX_ANTIGRAVITY_TURNS_SETTING}'
            )
        next_agy = parsed_agy
    if dynamic_enabled is not None:
        if not isinstance(dynamic_enabled, bool):
            raise ValueError('dynamic_enabled must be a boolean')
        next_dyn = dynamic_enabled

    payload = {
        'max_codex_bridges': next_max,
        'max_antigravity_turns': next_agy,
        'dynamic_enabled': next_dyn,
    }
    resolved = _resolve_settings_data_dir(data_dir)
    resolved_key = str(resolved) if resolved is not None else None
    if resolved is not None:
        try:
            from tatai.storage import stores
            stores.set_kv(resolved, CONCURRENCY_SETTINGS_KV_KEY, payload)
        except Exception:
            _LOG.exception('Failed to persist concurrency settings')
    with _SETTINGS_LOCK:
        _SETTINGS_CACHE['loaded_dir'] = resolved_key
        _SETTINGS_CACHE['max_codex_bridges'] = next_max
        _SETTINGS_CACHE['max_antigravity_turns'] = next_agy
        _SETTINGS_CACHE['dynamic_enabled'] = next_dyn
    _RESOURCE_CONTROLLER.on_settings_changed(next_max)
    _AGY_RESOURCE_CONTROLLER.on_settings_changed(next_agy)
    for backoff in _PROVIDER_BACKOFFS.values():
        backoff.on_settings_changed(next_max)
    notify_all()
    return dict(payload)


def _sample_host_resources() -> dict[str, Any]:
    """Lightweight, zero-dependency host CPU & memory pressure snapshot."""
    cpu_count = max(1, int(os.cpu_count() or 4))
    load_1m = 0.0
    try:
        load_1m = float(os.getloadavg()[0])
    except (OSError, AttributeError):
        load_1m = 0.0
    load_ratio = round(load_1m / cpu_count, 3)

    mem_pressure = 'normal'
    mem_total_gb: float | None = None
    mem_available_gb: float | None = None
    if sys.platform == 'darwin' and isinstance(subprocess.Popen, type):
        try:
            out = subprocess.run(
                ['sysctl', '-n', 'kern.memorystatus_vm_pressure_level', 'hw.memsize'],
                capture_output=True, text=True, timeout=0.25, check=False,
            )
            if out.returncode == 0:
                lines = [ln.strip() for ln in (out.stdout or '').splitlines() if ln.strip()]
                if len(lines) >= 2:
                    level = int(lines[0])
                    mem_pressure = 'critical' if level >= 4 else ('warn' if level >= 2 else 'normal')
                    mem_total_gb = round(int(lines[1]) / (1024 ** 3), 2)
        except Exception:
            pass
        try:
            vm = subprocess.run(
                ['vm_stat'], capture_output=True, text=True, timeout=0.25, check=False,
            )
            if vm.returncode == 0 and vm.stdout:
                m_ps = _VM_STAT_PAGE_RE.search(vm.stdout)
                page_size = int(m_ps.group(1)) if m_ps else 16384
                counts = {k.strip().lower(): int(v) for k, v in _VM_STAT_COUNT_RE.findall(vm.stdout)}
                avail_pages = (
                    counts.get('free', 0)
                    + counts.get('inactive', 0)
                    + counts.get('speculative', 0)
                    + counts.get('purgeable', 0)
                )
                if avail_pages > 0:
                    mem_available_gb = round((avail_pages * page_size) / (1024 ** 3), 2)
        except Exception:
            pass
    return {
        'cpu_count': cpu_count,
        'load_1m': round(load_1m, 2),
        'load_ratio': load_ratio,
        'mem_pressure': mem_pressure,
        'mem_available_gb': mem_available_gb,
        'mem_total_gb': mem_total_gb,
    }


class _SystemResourceController:
    """AIMD-style adaptive ceiling controller with hysteresis and 429 negative feedback."""

    def __init__(self, sampler: Callable[[], dict[str, Any]] | None = None):
        self._lock = threading.Lock()
        self._sampler = sampler or _sample_host_resources
        self._last_sampled_at = 0.0
        self._last_sample: dict[str, Any] = {
            'cpu_count': max(1, int(os.cpu_count() or 4)),
            'load_1m': 0.0,
            'load_ratio': 0.0,
            'mem_pressure': 'normal',
            'mem_available_gb': None,
            'mem_total_gb': None,
        }
        self._effective_limit: int | None = None
        self._idle_streak = 0
        self._rate_limit_until = 0.0
        self._mode = 'expanded'

    def on_settings_changed(self, new_ceiling: int) -> None:
        with self._lock:
            self._effective_limit = new_ceiling
            self._idle_streak = 0
            self._last_sampled_at = 0.0

    def record_rate_limit(self, cooldown_secs: float = _RATE_LIMIT_COOLDOWN_SECS) -> None:
        now = time.monotonic()
        with self._lock:
            self._rate_limit_until = max(self._rate_limit_until, now + max(5.0, float(cooldown_secs)))
            self._idle_streak = 0
            if self._effective_limit is not None:
                self._effective_limit = max(4, self._effective_limit - 2)
            self._mode = 'backoff_429'

    def effective_codex_limit(self, configured_ceiling: int, *, dynamic_enabled: bool, force_sample: bool = False) -> int:
        ceiling = _clamp_codex_limit(configured_ceiling)
        if not dynamic_enabled:
            with self._lock:
                self._effective_limit = ceiling
                self._mode = 'fixed'
            return ceiling

        floor = min(ceiling, 4)
        now = time.monotonic()
        need_sample = False
        with self._lock:
            if force_sample or self._effective_limit is None or (now - self._last_sampled_at) >= _RESOURCE_SAMPLE_TTL_SECS:
                need_sample = True
        if need_sample:
            try:
                sample = self._sampler()
            except Exception:
                sample = dict(self._last_sample)
        else:
            sample = None

        increased = False
        with self._lock:
            if sample is not None:
                self._last_sample = sample
                self._last_sampled_at = now
            cur_sample = self._last_sample
            prev = self._effective_limit
            current = ceiling if prev is None else max(floor, min(ceiling, prev))

            load_ratio = float(cur_sample.get('load_ratio') or 0.0)
            mem_pressure = str(cur_sample.get('mem_pressure') or 'normal')
            avail_gb = cur_sample.get('mem_available_gb')
            rate_limited = now < self._rate_limit_until

            abundant = mem_pressure == 'normal' and (avail_gb is None or avail_gb >= 6.0)
            if mem_pressure == 'critical' or (avail_gb is not None and avail_gb < 1.5):
                next_lim = floor
                self._idle_streak = 0
                self._mode = 'throttled_critical'
            elif mem_pressure == 'warn' or (avail_gb is not None and avail_gb < 3.0):
                next_lim = floor if load_ratio >= 1.5 else max(floor, ceiling // 2)
                self._idle_streak = 0
                self._mode = 'throttled_critical' if load_ratio >= 1.5 else 'throttled_pressure'
            elif abundant and load_ratio >= 1.5:
                next_lim = max(floor, ceiling // 2) if load_ratio >= 2.5 else max(floor, int(round(ceiling * 0.75)))
                self._idle_streak = 0
                self._mode = 'throttled_pressure' if load_ratio >= 2.5 else 'throttled_load'
            elif not abundant and load_ratio >= 1.15:
                next_lim = floor
                self._idle_streak = 0
                self._mode = 'throttled_critical'
            elif not abundant and load_ratio >= 0.85:
                next_lim = max(floor, ceiling // 2)
                self._idle_streak = 0
                self._mode = 'throttled_pressure'
            elif rate_limited:
                next_lim = max(floor, min(current, max(floor, ceiling - 2)))
                self._idle_streak = 0
                self._mode = 'backoff_429'
            elif load_ratio >= 0.65 or (avail_gb is not None and avail_gb < 6.0):
                next_lim = current
                self._idle_streak = 0
                self._mode = 'steady'
            else:
                if current < ceiling:
                    self._idle_streak += 1
                    if self._idle_streak >= 2:
                        next_lim = min(ceiling, current + 2)
                        self._idle_streak = 0
                    else:
                        next_lim = current
                else:
                    next_lim = ceiling
                    self._idle_streak = 0
                self._mode = 'expanded' if next_lim >= ceiling else 'recovering'

            self._effective_limit = next_lim
            increased = prev is not None and next_lim > prev

        if increased:
            notify_all()
        return next_lim

    def snapshot(self, configured_ceiling: int, *, dynamic_enabled: bool, force_sample: bool = False) -> dict[str, Any]:
        effective = self.effective_codex_limit(
            configured_ceiling, dynamic_enabled=dynamic_enabled, force_sample=force_sample,
        )
        now = time.monotonic()
        with self._lock:
            return {
                **self._last_sample,
                'effective_codex_total': effective,
                'rate_limited': now < self._rate_limit_until,
                'mode': self._mode,
            }


def codex_provider_bucket(provider: str | None) -> str:
    """Map a Codex model_provider name to an isolated upstream bucket ('aiden' | 'ark' | 'official')."""
    cleaned = str(provider or '').strip().lower()
    if not cleaned or cleaned == 'openai':
        return 'official'
    if cleaned in {'aiden_gw', 'aiden'}:
        return 'aiden'
    return 'ark'


class _ProviderRateLimitBackoff:
    """Per-upstream-provider 429 negative feedback limiter (independent of other providers)."""

    def __init__(self, bucket: str):
        self.bucket = bucket
        self._lock = threading.Lock()
        self._rate_limit_until = 0.0
        self._backoff_limit: int | None = None
        self._recovery_step_at = 0.0

    def on_settings_changed(self, new_ceiling: int) -> None:
        ceiling = max(1, int(new_ceiling))
        with self._lock:
            if self._backoff_limit is not None:
                self._backoff_limit = min(self._backoff_limit, ceiling)

    def record_rate_limit(self, current_ceiling: int, cooldown_secs: float = _RATE_LIMIT_COOLDOWN_SECS) -> int:
        now = time.monotonic()
        ceiling = max(1, int(current_ceiling))
        floor = min(ceiling, 2)
        with self._lock:
            self._rate_limit_until = max(self._rate_limit_until, now + max(5.0, float(cooldown_secs)))
            base = ceiling if self._backoff_limit is None else min(self._backoff_limit, ceiling)
            step = 2 if ceiling >= 4 else 1
            self._backoff_limit = max(floor, base - step)
            self._recovery_step_at = self._rate_limit_until
            return self._backoff_limit

    def clear(self) -> None:
        with self._lock:
            self._rate_limit_until = 0.0
            self._backoff_limit = None
            self._recovery_step_at = 0.0

    def effective_limit(self, base_ceiling: int) -> int:
        ceiling = max(1, int(base_ceiling))
        now = time.monotonic()
        with self._lock:
            if self._backoff_limit is None:
                return ceiling
            if now < self._rate_limit_until:
                floor = min(ceiling, 2)
                return max(floor, min(ceiling, self._backoff_limit))
            elapsed = now - self._recovery_step_at
            if elapsed >= 0.0:
                steps = int(elapsed // 10.0) + 1
                recovered = self._backoff_limit + steps * 2
                if recovered >= ceiling:
                    self._backoff_limit = None
                    return ceiling
                self._backoff_limit = recovered
                self._recovery_step_at = now + 10.0
                return recovered
            return min(ceiling, self._backoff_limit)

    def is_rate_limited(self) -> bool:
        with self._lock:
            return time.monotonic() < self._rate_limit_until


_RESOURCE_CONTROLLER = _SystemResourceController()
_AGY_RESOURCE_CONTROLLER = _SystemResourceController()
_PROVIDER_BACKOFFS: dict[str, _ProviderRateLimitBackoff] = {
    bucket: _ProviderRateLimitBackoff(bucket) for bucket in CODEX_PROVIDER_BUCKETS
}


def record_upstream_rate_limit(
    pool: str = 'codex_bridge',
    cooldown_secs: float = _RATE_LIMIT_COOLDOWN_SECS,
    *,
    provider: str | None = None,
) -> None:
    """Apply temporary dynamic backoff when upstream API returns 429 / rate limit.

    When `provider` is supplied for a Codex pool, only that upstream provider's
    bucket (`aiden` / `ark` / `official`) is throttled so other providers are
    never penalized.
    """
    if pool in {'codex_bridge', 'codex_exec', 'global_worker'}:
        if provider is not None:
            bucket = codex_provider_bucket(provider)
            backoff = _PROVIDER_BACKOFFS.get(bucket)
            if backoff is not None:
                backoff.record_rate_limit(_codex_bridge_total_limit(), cooldown_secs=cooldown_secs)
                notify_all()
                return
        _RESOURCE_CONTROLLER.record_rate_limit(cooldown_secs=cooldown_secs)
    elif pool == 'antigravity':
        _AGY_RESOURCE_CONTROLLER.record_rate_limit(cooldown_secs=cooldown_secs)


def reset_provider_rate_limits() -> None:
    """Clear per-provider 429 backoff states (primarily for isolated tests)."""
    for backoff in _PROVIDER_BACKOFFS.values():
        backoff.clear()
    notify_all()


def _codex_bridge_priority_reserve(total: int) -> int:
    total_i = max(1, int(total))
    if total_i <= 12:
        return DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE
    return min(6, max(DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE, total_i // 4))


def _codex_bridge_total_limit() -> int:
    env_val = _optional_positive_env_int('TOWER_MAX_CODEX_BRIDGES')
    if env_val is not None:
        return env_val
    cfg = get_concurrency_settings()
    return _RESOURCE_CONTROLLER.effective_codex_limit(
        cfg['max_codex_bridges'], dynamic_enabled=cfg['dynamic_enabled'],
    )


def _codex_bridge_worker_limit() -> int:
    total = _codex_bridge_total_limit()
    return derived_worker_limit(
        total,
        _codex_bridge_priority_reserve(total),
        env_override=_optional_positive_env_int('TOWER_MAX_CODEX_BRIDGE_WORKERS'),
    )


def _codex_provider_total_limit(bucket: str) -> int:
    base = _codex_bridge_total_limit()
    backoff = _PROVIDER_BACKOFFS.get(bucket)
    if backoff is None:
        return base
    return backoff.effective_limit(base)


def _codex_provider_worker_limit(bucket: str) -> int:
    total = _codex_provider_total_limit(bucket)
    return derived_worker_limit(
        total,
        _codex_bridge_priority_reserve(total),
        env_override=_optional_positive_env_int('TOWER_MAX_CODEX_BRIDGE_WORKERS'),
    )


def _global_worker_limit() -> int:
    env_val = _optional_positive_env_int('TOWER_MAX_CONCURRENT_WORKERS')
    if env_val is not None:
        return env_val
    # Scale the global worker cap with both Codex and Antigravity worker ceilings so neither pool
    # is artificially choked by a lower static global cap when the user raises the ceiling.
    return max(
        DEFAULT_MAX_CONCURRENT_WORKERS,
        _codex_bridge_worker_limit() + 2,
        _antigravity_worker_limit() + 2,
    )


def _codex_exec_total_limit() -> int:
    env_val = _optional_positive_env_int('TOWER_MAX_CODEX_EXEC')
    if env_val is not None:
        return env_val
    return max(DEFAULT_MAX_CODEX_EXEC, min(4, _codex_bridge_total_limit() // 3))


def _codex_exec_worker_limit() -> int:
    total = _codex_exec_total_limit()
    return derived_worker_limit(
        total,
        DEFAULT_CODEX_EXEC_PRIORITY_RESERVE,
        env_override=_optional_positive_env_int('TOWER_MAX_CODEX_EXEC_WORKERS'),
    )


def _antigravity_total_limit() -> int:
    env_val = _optional_positive_env_int('TOWER_MAX_ANTIGRAVITY_TURNS')
    if env_val is not None:
        return env_val
    cfg = get_concurrency_settings()
    return _AGY_RESOURCE_CONTROLLER.effective_codex_limit(
        cfg['max_antigravity_turns'], dynamic_enabled=cfg['dynamic_enabled'],
    )


def _antigravity_worker_limit() -> int:
    total = _antigravity_total_limit()
    return derived_worker_limit(
        total,
        DEFAULT_ANTIGRAVITY_PRIORITY_RESERVE,
        env_override=_optional_positive_env_int('TOWER_MAX_ANTIGRAVITY_WORKERS'),
    )


def _codex_provider_pool_snapshot(bucket: str) -> dict[str, Any]:
    limiter = _CODEX_PROVIDER_LIMITERS[bucket]
    st = limiter.stats()
    st['rate_limited'] = _PROVIDER_BACKOFFS[bucket].is_rate_limited()
    return st


def codex_provider_runtime_stats() -> dict[str, dict[str, Any]]:
    """Read-only runtime snapshot of per-upstream Codex provider buckets."""
    return {
        f'codex_{bucket}': _codex_provider_pool_snapshot(bucket)
        for bucket in CODEX_PROVIDER_BUCKETS
    }


def concurrency_settings_payload(data_dir=None, *, force_sample: bool = False) -> dict[str, Any]:
    """Full settings + live dynamic resource snapshot for `/api/concurrency/settings`."""
    cfg = get_concurrency_settings(data_dir)
    env_override = _optional_positive_env_int('TOWER_MAX_CODEX_BRIDGES')
    env_override_agy = _optional_positive_env_int('TOWER_MAX_ANTIGRAVITY_TURNS')
    resource = _RESOURCE_CONTROLLER.snapshot(
        cfg['max_codex_bridges'],
        dynamic_enabled=cfg['dynamic_enabled'],
        force_sample=force_sample,
    )
    resource_agy = _AGY_RESOURCE_CONTROLLER.snapshot(
        cfg['max_antigravity_turns'],
        dynamic_enabled=cfg['dynamic_enabled'],
        force_sample=force_sample,
    )
    bridge_stats = _CODEX_BRIDGE_LIMITER.stats()
    agy_stats = _ANTIGRAVITY_LIMITER.stats()
    global_stats = _GLOBAL_WORKER_LIMITER.stats()
    provider_pools: dict[str, dict[str, Any]] = {}
    for bucket in CODEX_PROVIDER_BUCKETS:
        st = _codex_provider_pool_snapshot(bucket)
        provider_pools[bucket] = {
            'active_total': st['active_total'],
            'active_worker': st['active_worker'],
            'active_priority': st['active_priority'],
            'queued': st['queued'],
            'limit_total': st['limit_total'],
            'limit_worker': st['limit_worker'],
            'rate_limited': st['rate_limited'],
        }
    return {
        'ok': True,
        'max_codex_bridges': cfg['max_codex_bridges'],
        'max_antigravity_turns': cfg['max_antigravity_turns'],
        'min_limit': MIN_CODEX_BRIDGES_SETTING,
        'max_limit': MAX_CODEX_BRIDGES_SETTING,
        'max_limit_antigravity': MAX_ANTIGRAVITY_TURNS_SETTING,
        'dynamic_enabled': cfg['dynamic_enabled'],
        'env_override': env_override,
        'env_override_antigravity': env_override_agy,
        'effective_codex_total': bridge_stats['limit_total'],
        'effective_codex_worker': bridge_stats['limit_worker'],
        'effective_antigravity_total': agy_stats['limit_total'],
        'effective_antigravity_worker': agy_stats['limit_worker'],
        'effective_global_worker': global_stats['limit_worker'],
        'active_codex': bridge_stats['active_total'],
        'queued_codex': bridge_stats['queued'],
        'active_antigravity': agy_stats['active_total'],
        'queued_antigravity': agy_stats['queued'],
        'provider_pools': provider_pools,
        'resource': resource,
        'resource_antigravity': resource_agy,
    }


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

_CODEX_PROVIDER_LIMITERS: dict[str, ConcurrencyLaneLimiter] = {
    bucket: ConcurrencyLaneLimiter(
        f'codex_bridge_{bucket}',
        limit_total=(lambda b=bucket: _codex_provider_total_limit(b)),
        limit_worker=(lambda b=bucket: _codex_provider_worker_limit(b)),
        priority_reserve=DEFAULT_CODEX_BRIDGE_PRIORITY_RESERVE,
        condition=_SHARED_POOL_CONDITION,
    )
    for bucket in CODEX_PROVIDER_BUCKETS
}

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


def codex_provider_limiter(provider: str | None) -> ConcurrencyLaneLimiter:
    bucket = codex_provider_bucket(provider)
    return _CODEX_PROVIDER_LIMITERS[bucket]


def acquire_codex_bridge_slot(
    *,
    lane: str = LANE_WORKER,
    provider: str | None = None,
    cancel_event: threading.Event | None = None,
    stop_event: threading.Event | None = None,
    timeout: float | None = None,
    progress_aware: bool = False,
    activity_probe: Callable[[], float | None] | None = None,
    max_total_wait: float | None = 3600.0,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
) -> SlotLease:
    """Atomically acquire both the local Codex bridge slot and the upstream provider bucket slot."""
    bucket_limiter = codex_provider_limiter(provider)
    return _CODEX_BRIDGE_LIMITER.acquire(
        lane=lane,
        cancel_event=cancel_event,
        stop_event=stop_event,
        timeout=timeout,
        progress_aware=progress_aware,
        activity_probe=activity_probe,
        max_total_wait=max_total_wait,
        extra_limiters=(bucket_limiter,),
        on_wait=on_wait,
    )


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
    progress_aware: bool = False,
    activity_probe: Callable[[], float | None] | None = None,
    max_total_wait: float | None = 3600.0,
) -> SlotLease:
    return get_limiter(pool).acquire(
        lane=lane,
        cancel_event=cancel_event,
        stop_event=stop_event,
        timeout=timeout,
        progress_aware=progress_aware,
        activity_probe=activity_probe,
        max_total_wait=max_total_wait,
    )


def slot(
    pool: str,
    *,
    lane: str = LANE_WORKER,
    cancel_event: threading.Event | None = None,
    stop_event: threading.Event | None = None,
    timeout: float | None = None,
    progress_aware: bool = False,
    activity_probe: Callable[[], float | None] | None = None,
    max_total_wait: float | None = 3600.0,
):
    return get_limiter(pool).slot(
        lane=lane,
        cancel_event=cancel_event,
        stop_event=stop_event,
        timeout=timeout,
        progress_aware=progress_aware,
        activity_probe=activity_probe,
        max_total_wait=max_total_wait,
    )


def notify_all() -> None:
    """Wake all threads waiting on any built-in concurrency pool."""
    with _SHARED_POOL_CONDITION:
        _SHARED_POOL_CONDITION.notify_all()


def concurrency_runtime_stats(*, include_provider_pools: bool = False) -> dict[str, dict[str, Any]]:
    """Read-only runtime snapshot of all concurrency pools for /api/runtime-metrics."""
    result = {name: limiter.stats() for name, limiter in _POOLS.items()}
    provider_stats = codex_provider_runtime_stats()
    result['codex_bridge']['provider_pools'] = {
        bucket: provider_stats[f'codex_{bucket}']
        for bucket in CODEX_PROVIDER_BUCKETS
    }
    if include_provider_pools:
        result.update(provider_stats)
    return result


def reset_runtime_stats() -> None:
    """Reset cumulative counters on all built-in pools (for isolated tests)."""
    for limiter in _POOLS.values():
        limiter.reset_stats()
    for limiter in _CODEX_PROVIDER_LIMITERS.values():
        limiter.reset_stats()
