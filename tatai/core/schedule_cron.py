"""Calendar and wall-clock calculations for the Tower scheduler."""

from bisect import bisect_left
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta, timezone
from functools import lru_cache
import math
import os
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MINUTE = 60
_DAY = timedelta(days=1)
_OFFSET = re.compile(r'([+-])([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?')
_CLOCK = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_MONTH_NAMES = dict(zip('jan feb mar apr may jun jul aug sep oct nov dec'.split(), range(1, 13)))
_WEEKDAY_NAMES = dict(zip('sun mon tue wed thu fri sat'.split(), range(7)))


def resolve_timezone(tz_name=None):
    """Return a (tzinfo, name) pair. A resolved name can be stored and parsed again."""
    if tz_name is not None and not isinstance(tz_name, str):
        raise ValueError('timezone 必须是时区名称或固定偏移')
    name = (tz_name or '').strip()
    if name:
        try:
            zone = ZoneInfo(name)
            return zone, zone.key
        except (ZoneInfoNotFoundError, ValueError):
            match = _OFFSET.fullmatch(name)
            if match:
                sign, hour, minute, second = match.groups()
                if int(hour) < 24 and int(minute) < 60 and int(second or 0) < 60:
                    offset = timedelta(hours=int(hour), minutes=int(minute), seconds=int(second or 0))
                    zone = timezone(offset if sign == '+' else -offset)
                    return zone, zone.tzname(None).removeprefix('UTC') or 'UTC'
            if name == 'UTC':
                return timezone.utc, 'UTC'
            raise ValueError(f'无效时区 {name!r}') from None

    local = datetime.now().astimezone()
    name = getattr(local.tzinfo, 'key', None)
    if not name:
        setting = os.environ.get('TZ')
        if setting is None:
            try:
                localtime = str(Path('/etc/localtime').resolve())
                setting = localtime.partition('/zoneinfo/')[2]
            except (OSError, RuntimeError):
                setting = ''
        name = setting.lstrip(':')
    if name:
        try:
            named_zone = ZoneInfo(name)
            if local.astimezone(named_zone).utcoffset() == local.utcoffset():
                return named_zone, named_zone.key
        except (ZoneInfoNotFoundError, ValueError):
            pass
    fixed_zone = timezone(local.utcoffset())
    return fixed_zone, fixed_zone.tzname(None).removeprefix('UTC') or 'UTC'


def _field_value(token, names, lower, upper):
    if token in names:
        return names[token]
    if re.fullmatch(r'[0-9]{1,2}', token) and lower <= int(token) <= upper:
        return int(token)
    raise ValueError(f'无效字段值 {token!r}，范围为 {lower}–{upper}')


def _parse_field(field, lower, upper, *, names=None, weekday=False):
    names = names or {}
    values = set()
    for part in field.lower().split(','):
        base, slash, step_text = part.partition('/')
        step = 1
        if slash:
            if not re.fullmatch(r'[0-9]+', step_text) or not int(step_text):
                raise ValueError('步长必须为正整数')
            step = int(step_text)
        if base == '*':
            start, stop = lower, upper
        elif '-' in base:
            first, last = base.split('-', 1)
            start = _field_value(first, names, lower, upper)
            stop = _field_value(last, names, lower, upper)
            if weekday and last == 'sun' and start:
                stop = 7
            if start > stop:
                raise ValueError('范围起点不得大于终点')
        else:
            if slash:
                raise ValueError('步长需配合 * 或范围使用')
            start = stop = _field_value(base, names, lower, upper)
        values.update(range(start, stop + 1, step))
    return frozenset(value % 7 for value in values) if weekday else frozenset(values)


@dataclass(frozen=True)
class _Cron:
    minutes_of_day: tuple
    month_days: frozenset
    months: tuple
    weekdays: frozenset
    day_uses_star: bool
    weekday_uses_star: bool

    def matching_days(self, year, month):
        first_weekday, last_day = monthrange(year, month)
        if self.day_uses_star and self.weekday_uses_star and len(self.month_days) == 31 and len(self.weekdays) == 7:
            return range(1, last_day + 1)
        days = []
        for day in range(1, last_day + 1):
            in_month_days = day in self.month_days
            in_weekdays = (first_weekday + day) % 7 in self.weekdays
            if self.day_uses_star or self.weekday_uses_star:
                matches = in_month_days and in_weekdays
            else:
                matches = in_month_days or in_weekdays
            if matches:
                days.append(day)
        return days

    def dates(self, start, end, direction):
        """Visit matching calendar dates, jumping over unselected months."""
        months = self.months if direction == 1 else reversed(self.months)
        months = tuple(months)
        for year in range(start.year, end.year + direction, direction):
            for month in months:
                if year == start.year and (month - start.month) * direction < 0:
                    continue
                if year == end.year and (month - end.month) * direction > 0:
                    break
                days = self.matching_days(year, month)
                for day in days if direction == 1 else reversed(days):
                    current = date(year, month, day)
                    if (current - start).days * direction >= 0 and (end - current).days * direction >= 0:
                        yield current


@lru_cache(maxsize=128)
def _parse_cron(expr):
    fields = expr.split()
    if len(fields) != 5:
        raise ValueError('Cron 表达式必须包含分、时、日、月、星期五段')
    minute, hour, day, month, weekday = fields
    parsed = []
    for label, field, lower, upper, names, is_weekday in (
        ('分', minute, 0, 59, None, False),
        ('时', hour, 0, 23, None, False),
        ('日', day, 1, 31, None, False),
        ('月', month, 1, 12, _MONTH_NAMES, False),
        ('星期', weekday, 0, 7, _WEEKDAY_NAMES, True),
    ):
        try:
            parsed.append(_parse_field(field, lower, upper, names=names, weekday=is_weekday))
        except ValueError as exc:
            raise ValueError(f'Cron {label}字段 {field!r} 无效：{exc}') from exc
    minutes, hours, days, months, weekdays = parsed
    return _Cron(
        tuple(sorted(h * 60 + m for h in hours for m in minutes)), days, tuple(sorted(months)), weekdays,
        day.startswith('*'), weekday.startswith('*'),
    )


def validate_cron(expr):
    """Validate a five-field Vixie cron expression and return its parsed form."""
    if not isinstance(expr, str) or len(expr) > 1024:
        raise ValueError('cron_expr 必须是最多 1024 字符的 Cron 表达式')
    return _parse_cron(expr)


def _wall_candidates(wall, zone):
    first = wall.replace(tzinfo=zone, fold=0).timestamp()
    second = wall.replace(tzinfo=zone, fold=1).timestamp()
    if first == second:
        return (first,)
    return tuple(sorted(
        ts for ts in (first, second) if datetime.fromtimestamp(ts, zone).replace(tzinfo=None) == wall
    ))


def _midnight(day, zone):
    """Return a fast-path epoch base for an ordinary local day."""
    wall = datetime.combine(day, wall_time())
    start = wall.replace(tzinfo=zone, fold=0)
    offset = start.utcoffset()
    end = datetime.combine(day, wall_time(23, 59))
    if (
        start.replace(fold=1).utcoffset() == offset
        and end.replace(tzinfo=zone, fold=0).utcoffset() == offset
        and end.replace(tzinfo=zone, fold=1).utcoffset() == offset
    ):
        return start.timestamp()
    return None


def _transition_slots(cron, day, zone):
    midnight = datetime.combine(day, wall_time())
    for minute in cron.minutes_of_day:
        yield from _wall_candidates(midnight + timedelta(minutes=minute), zone)


def _add_days(day, delta):
    return date.fromordinal(min(date.max.toordinal(), max(1, day.toordinal() + delta)))


def _minute_index(minutes, ts, base):
    index = bisect_left(minutes, (ts - base) / _MINUTE)
    # Subtracting midnight can round a boundary onto an adjacent slot.
    if index < len(minutes) and base + minutes[index] * _MINUTE < ts:
        return index + 1
    return index


def _find_cron(cron, boundary, zone, direction):
    local_day = datetime.fromtimestamp(boundary, zone).date()
    last_year = max(1, min(9999, local_day.year + direction * 400))
    end = date(last_year, 12, 31) if direction == 1 else date(last_year, 1, 1)
    # An offset change around midnight can repeat minutes from the adjacent date.
    start = local_day if _midnight(local_day, zone) is not None else _add_days(local_day, -direction)
    best = None
    for day in cron.dates(start, end, direction):
        base = _midnight(day, zone)
        if base is None:
            candidates = (ts for ts in _transition_slots(cron, day, zone) if (ts - boundary) * direction > 0)
            select = min if direction == 1 else max
            candidate = select(candidates, default=None)
        else:
            index = _minute_index(cron.minutes_of_day, boundary, base)
            if direction == -1:
                index -= 1
            elif index < len(cron.minutes_of_day) and base + cron.minutes_of_day[index] * _MINUTE <= boundary:
                index += 1
            candidate = base + cron.minutes_of_day[index] * _MINUTE if 0 <= index < len(cron.minutes_of_day) else None
        if candidate is not None and (best is None or (candidate - best) * direction < 0):
            best = candidate
        if best is not None and (base is not None or abs((day - start).days) > 1):
            break
    return best


def next_cron_time(expr, after_ts, tz_name=None):
    """Return the first matching Unix timestamp strictly after after_ts, or None."""
    zone, _ = resolve_timezone(tz_name)
    return _find_cron(validate_cron(expr), after_ts, zone, 1)


def validate_quiet_hours(cfg):
    if cfg is None:
        return None
    if not isinstance(cfg, dict) or set(cfg) != {'start', 'end', 'action'}:
        raise ValueError('quiet_hours 必须包含 start、end 和 action')
    start, end, action = cfg['start'], cfg['end'], cfg['action']
    if not all(isinstance(value, str) and _CLOCK.fullmatch(value) for value in (start, end)):
        raise ValueError('静默时段的 start 和 end 必须是 HH:MM')
    if start == end:
        raise ValueError('静默时段的开始和结束时间必须不同')
    if action not in ('defer', 'silent'):
        raise ValueError('静默时段 action 必须是 defer 或 silent')
    return dict(cfg)


def _quiet_boundary(day, clock, zone, *, end):
    wall = datetime.combine(day, wall_time.fromisoformat(clock))
    candidates = _wall_candidates(wall, zone)
    while not candidates:
        # A skipped wall-clock minute resolves to the first real minute after the gap.
        wall += timedelta(minutes=1)
        candidates = _wall_candidates(wall, zone)
    return candidates[-1] if end else candidates[0]


def _quiet_window_for_day(day, cfg, zone):
    end_day = _add_days(day, 1) if cfg['end'] < cfg['start'] else day
    return (
        _quiet_boundary(day, cfg['start'], zone, end=False),
        _quiet_boundary(end_day, cfg['end'], zone, end=True),
    )


def _quiet_window(ts, cfg, zone):
    if cfg:
        day = datetime.fromtimestamp(ts, zone).date()
        for start_day in (day, _add_days(day, -1)):
            start, end = _quiet_window_for_day(start_day, cfg, zone)
            if start <= ts < end:
                return start, end
    return None


def is_in_quiet_hours(ts, quiet_hours, tz_name=None):
    zone, _ = resolve_timezone(tz_name)
    return _quiet_window(ts, quiet_hours, zone) is not None


def next_quiet_end(ts, quiet_hours, tz_name=None):
    """Return the end timestamp of the current quiet window, or None outside it."""
    zone, _ = resolve_timezone(tz_name)
    window = _quiet_window(ts, quiet_hours, zone)
    return window[1] if window else None


class _Schedule:
    def __init__(self, job, *, anchor):
        self.zone, _ = resolve_timezone(job.get('timezone'))
        self.kind = job['schedule_kind']
        self.cron = validate_cron(job['cron_expr']) if self.kind == 'cron' else None
        self.run_at = job.get('run_at')
        self.interval = job.get('interval_seconds')
        self.anchor = job.get('created_at', anchor)
        cfg = job.get('quiet_hours')
        self.quiet_hours = cfg if cfg and cfg['action'] == 'defer' else None

    def _raw_time(self, boundary, direction):
        if self.kind == 'cron':
            return _find_cron(self.cron, boundary, self.zone, direction)
        if self.kind == 'once':
            return self.run_at if (self.run_at - boundary) * direction > 0 else None
        if self.kind != 'interval':
            raise ValueError(f'未知定时类型 {self.kind!r}')
        index = max(1, math.floor((boundary - self.anchor) / self.interval))
        slot = self.anchor + index * self.interval
        if direction == 1 and slot <= boundary:
            slot = self.anchor + (index + 1) * self.interval
        elif direction == -1 and slot >= boundary:
            slot = self.anchor + (index - 1) * self.interval if index > 1 else None
        return slot

    def after(self, ts):
        if self.kind == 'once':
            window = _quiet_window(self.run_at, self.quiet_hours, self.zone)
            slot = window[1] if window else self.run_at
            return slot if slot > ts else None
        window = _quiet_window(ts, self.quiet_hours, self.zone)
        boundary = math.nextafter(window[0], -math.inf) if window else ts
        slot = self._raw_time(boundary, 1)
        if slot is None:
            return None
        window = _quiet_window(slot, self.quiet_hours, self.zone)
        return window[1] if window else slot

    def latest(self, ts):
        if self.kind == 'once':
            return self.after(-math.inf)
        slot = self._raw_time(math.nextafter(ts, math.inf), -1)
        if slot is None:
            return None
        window = _quiet_window(slot, self.quiet_hours, self.zone)
        if not window:
            return slot
        if window[1] <= ts:
            return window[1]
        slot = self._raw_time(window[0], -1)
        previous = _quiet_window(slot, self.quiet_hours, self.zone) if slot is not None else None
        return previous[1] if previous else slot

    def _raw_count(self, start, stop):
        if start >= stop:
            return 0
        if self.kind == 'once':
            return int(start <= self.run_at < stop)
        if self.kind == 'interval':
            first = self._raw_time(math.nextafter(start, -math.inf), 1)
            latest = self._raw_time(stop, -1)
            return round((latest - first) / self.interval) + 1 if latest is not None and latest >= first else 0

        first_day = _add_days(datetime.fromtimestamp(start, self.zone).date(), -1)
        last_day = _add_days(datetime.fromtimestamp(stop, self.zone).date(), 1)
        total = 0
        for day in self.cron.dates(first_day, last_day, 1):
            base = _midnight(day, self.zone)
            if base is None:
                total += sum(start <= ts < stop for ts in _transition_slots(self.cron, day, self.zone))
            else:
                minutes = self.cron.minutes_of_day
                total += _minute_index(minutes, stop, base) - _minute_index(minutes, start, base)
        return total

    def count(self, start, stop):
        """Count effective slots in [start, stop), coalescing deferred runs."""
        if start >= stop:
            return 0
        if self.kind == 'once':
            return int(start <= self.after(-math.inf) < stop)
        total = self._raw_count(start, stop)
        if self.quiet_hours:
            day = _add_days(datetime.fromtimestamp(start, self.zone).date(), -1)
            last_day = datetime.fromtimestamp(stop, self.zone).date()
            while day <= last_day:
                quiet_start, quiet_end = _quiet_window_for_day(day, self.quiet_hours, self.zone)
                total -= self._raw_count(max(start, quiet_start), min(stop, quiet_end))
                if start <= quiet_end < stop and self._raw_count(quiet_start, quiet_end):
                    total += not self._raw_count(quiet_end, math.nextafter(quiet_end, math.inf))
                if day == last_day:
                    break
                day += _DAY
        return total


def compute_next_run(job, *, after_ts):
    return _Schedule(job, anchor=after_ts).after(after_ts)


def preview_next_runs(spec, *, now_ts=None, count=5):
    """Return objects with scheduled_for (Unix seconds) and local_iso."""
    now = time.time() if now_ts is None else now_ts
    if spec['schedule_kind'] == 'once' and spec.get('run_at') is None and 'delay_seconds' in spec:
        spec = dict(spec, run_at=now + spec['delay_seconds'])
    schedule = _Schedule(spec, anchor=now)
    result = []
    for _ in range(count):
        slot = schedule.after(now)
        if slot is None:
            break
        result.append({'scheduled_for': slot, 'local_iso': datetime.fromtimestamp(slot, schedule.zone).isoformat()})
        now = slot
    return result


def resolve_misfire(job, *, now_ts):
    """Classify a due occurrence and advance past backlog for a misfire.

    missed_count is the number of due occurrences over 60 seconds late,
    including any such occurrence selected for recovery.
    """
    due = job.get('next_run_at')
    if due is None or due > now_ts:
        raise ValueError('任务尚未到期')
    schedule = _Schedule(job, anchor=due - (job.get('interval_seconds') or 0))
    if now_ts - due <= _MINUTE:
        return {
            'action': 'run', 'scheduled_for': due, 'next_run_at': schedule.after(due),
            'trigger_source': 'scheduled', 'missed_count': 0,
        }

    policy = job['misfire_policy']
    selected = schedule.latest(now_ts) if policy == 'run_latest' else due
    selected = max(due, selected) if selected is not None else due
    if now_ts - selected > job['misfire_grace_seconds']:
        action = 'missed'
    elif policy == 'skip':
        action = 'skip'
    else:
        action = 'run'
    return {
        'action': action, 'scheduled_for': selected, 'next_run_at': schedule.after(now_ts),
        'trigger_source': 'misfire', 'missed_count': schedule.count(due, now_ts - _MINUTE),
    }
