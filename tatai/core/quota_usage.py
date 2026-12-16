"""Rolling local token usage by host, model and visible session."""
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time

import antigravity_sessions
import cli_continuations
import project_groups
import session_hosts
from observed_sessions import clean_model_name

from tatai import paths
from tatai.core import teams
from tatai.core.ids import UUID_TEXT

HOSTS = {'codex': 'Codex', 'claude': 'Claude', 'antigravity': 'Antigravity'}
WINDOWS = {'5h': 5 * 3600, '24h': 24 * 3600, '7d': 7 * 86400}
RETENTION = WINDOWS['7d'] + 3600
MAX_CACHED_FILES = 1024
MAX_EVENTS_PER_FILE = 4096
MAX_TOTAL_EVENTS = 65536
FIELDS = ('uncachedInputTokens', 'cacheReadTokens', 'cacheWriteTokens', 'outputTokens')
WEIGHTS = dict(zip(FIELDS, (1, 0.1, 1.25, 5)))
ZERO = (0, 0, 0, 0)
CODEX_FILE = re.compile(rf'({UUID_TEXT.pattern})\.jsonl(?:\.zst)?$')
AGY_DIRS = ('antigravity', 'antigravity-ide', 'antigravity-cli')
CODEX_MARKERS = (b'"session_meta"', b'"turn_context"', b'"token_count"')
NOTES = (
    '统计本机日志中可读取的用量。额度加权用于估算相对消耗。',
    'Antigravity 缺失模型时沿用同会话可用模型，仍无法识别的计入未标注模型。',
)


def valid_model_id(value):
    return bool(value and len(value) <= 150 and value == value.strip() and value.isprintable())


def _model(value):
    model = clean_model_name(value)
    return model if model not in ('unknown', 'all') and valid_model_id(model) else None


def _timestamp(value):
    if isinstance(value, (float, int)) and not isinstance(value, bool) and 0 < value < float('inf'):
        return value / 1000 if value >= 1e11 else float(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def _counts(usage, names):
    return tuple(value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63 else 0
                 for value in (usage.get(name) for name in names))


def _weights(counts):
    # Store twentieths of a weighted token to keep totals and ties exact.
    return sum(n * w for n, w in zip(counts, (20, 2, 25, 100)))


@dataclass(frozen=True)
class Event:
    at: float
    counts: tuple
    model: str = None
    identity: str = None
    original: bool = True


@dataclass
class FileUsage:
    stamp: tuple = ()
    offset: int = 0
    head: bytes = b''
    tail: bytes = b''
    events: dict = field(default_factory=dict)
    model: str = None
    context_model: str = None
    counters: tuple = None
    fork_at: float = None
    cwd: str = None


def _cwd(value):
    if isinstance(value, str) and value.startswith('/') and '\x00' not in value:
        return os.path.normpath(value)
    return None


def _antigravity_workspaces(home, wanted):
    """Read only workspace metadata, including the parent of a hidden worker."""
    workspaces, parents = {}, {}
    if not wanted:
        return workspaces
    for kind in AGY_DIRS:
        path = home / '.gemini' / kind / 'conversation_summaries.db'
        if _file_stamp(path) is None:
            continue
        connection = antigravity_sessions._open_readonly_sqlite(path)
        if connection is None:
            continue
        with closing(connection) as db:
            try:
                columns = {row[1] for row in db.execute('PRAGMA table_info(conversation_summaries)')}
                parent = 'parent_conversation_id' if 'parent_conversation_id' in columns else 'NULL'
                for cid, uris, parent_id in db.execute(
                        f'SELECT conversation_id, workspace_uris, {parent} FROM conversation_summaries'):
                    if cid not in workspaces:
                        cwd = antigravity_sessions._workspace_cwd(uris)
                        if cwd:
                            workspaces[cid] = cwd
                    if parent_id and cid != parent_id:
                        parents.setdefault(cid, parent_id)
            except sqlite3.Error:
                pass
            try:
                for cid, parent_id in db.execute('SELECT conversation_id, parent_id FROM conversation_parents'):
                    if parent_id and cid != parent_id:
                        parents.setdefault(cid, parent_id)
            except sqlite3.Error:
                pass

    resolved = {}
    for cid in wanted:
        current = cid
        seen = set()
        while current and current not in seen:
            if current in workspaces:
                resolved[cid] = workspaces[current]
                break
            seen.add(current)
            current = parents.get(current)
    return resolved


def _parse_codex(row, state, native, offset, cutoff):
    payload = row.get('payload')
    if not isinstance(payload, dict):
        return
    kind = row.get('type')
    at = _timestamp(row.get('timestamp'))
    if kind == 'session_meta':
        if payload.get('id') == native:
            state.cwd = _cwd(payload.get('cwd')) or state.cwd
            state.model = _model(payload.get('model')) or state.model
            if state.fork_at is None and (payload.get('forked_from_id') or payload.get('history_base')):
                state.fork_at = _timestamp(payload.get('timestamp')) or at
        return
    if kind == 'turn_context':
        state.cwd = _cwd(payload.get('cwd')) or state.cwd
        state.context_model = _model(payload.get('model'))
        return
    if kind != 'event_msg' or payload.get('type') != 'token_count':
        return
    info = payload.get('info')
    if not isinstance(info, dict):
        return
    total, last = info.get('total_token_usage'), info.get('last_token_usage')
    if not isinstance(total, dict):
        return
    names = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens', 'total_tokens')
    current = _counts(total, names)
    previous, state.counters = state.counters, current
    if current == previous or at is None or at < cutoff:
        return
    if state.fork_at is not None and at < state.fork_at:
        return
    if previous is None or current[-1] < previous[-1]:
        latest = _counts(last, names) if isinstance(last, dict) else None
        delta = latest if latest is not None and (current[-1] > latest[-1] or previous is not None) else current
    else:
        delta = tuple(max(0, curr - prev) for curr, prev in zip(current, previous))
    inp, cached, write, output, _ = delta
    # The raw input includes cache reads. Reasoning is a separate breakdown, not extra output.
    counts = (max(0, inp - cached), cached, write, output)
    if any(counts):
        state.events[offset] = Event(at, counts, state.context_model or state.model)


def _parse_claude(row, state, native, offset, cutoff):
    state.cwd = _cwd(row.get('cwd')) or state.cwd
    if row.get('type') != 'assistant':
        return
    at = _timestamp(row.get('timestamp'))
    message = row.get('message')
    if at is None or at < cutoff or not isinstance(message, dict) or not isinstance(message.get('usage'), dict):
        return
    model = _model(message.get('model'))
    if isinstance(message.get('model'), str) and message['model'].strip('<> ').lower() == 'synthetic':
        return
    counts = _counts(message['usage'], ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens'))
    if not any(counts):
        return
    message_id, request_id = message.get('id'), row.get('requestId')
    identity = None
    if isinstance(message_id, str) and message_id:
        identity = 'message:' + message_id
    elif isinstance(request_id, str) and request_id:
        identity = 'request:' + request_id
    event = Event(at, counts, model, identity, not row.get('sessionId') or row['sessionId'] == native)
    key = identity or offset
    prior = state.events.get(key)
    if prior is None or at >= prior.at:
        state.events[key] = event


def _parse_antigravity(row, state, native, offset, cutoff):
    step = row.get('step_index')
    if row.get('type') != 'PLANNER_RESPONSE' or row.get('source', 'MODEL') != 'MODEL' or type(step) is not int or step < 0:
        return
    state.cwd = _cwd(row.get('cwd')) or _cwd(row.get('workspace')) or state.cwd
    model = _model(row.get('model'))
    state.model = state.model or model
    at = _timestamp(row.get('created_at'))
    if at is None or at < cutoff:
        return
    # This host logs uncached input separately from cached reads (cache reads can exceed input).
    counts = _counts(row, ('input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'output_tokens'))
    if any(counts):
        previous = state.events.get(step)
        state.events[step] = Event(at, counts, model or (previous.model if previous else None))


PARSERS = {'codex': _parse_codex, 'claude': _parse_claude, 'antigravity': _parse_antigravity}


def _candidates(codex_root, home):
    for root in (codex_root, codex_root.with_name('archived_sessions')):
        for folder, _, files in os.walk(root):
            for filename in files:
                match = CODEX_FILE.search(filename)
                if match:
                    yield 'codex', match[1], Path(folder) / filename
    for project in (home / '.claude' / 'projects').glob('*'):
        if project.is_symlink() or not project.is_dir():
            continue
        for path in project.glob('*.jsonl'):
            if UUID_TEXT.fullmatch(path.stem):
                yield 'claude', path.stem, path
        for folder in project.glob('*/subagents'):
            if folder.is_symlink() or folder.parent.is_symlink() or not UUID_TEXT.fullmatch(folder.parent.name):
                continue
            for path in folder.glob('agent-*.jsonl'):
                yield 'claude', folder.parent.name, path
    for kind in AGY_DIRS:
        for conv in (home / '.gemini' / kind / 'brain').glob('*'):
            if conv.is_symlink() or not UUID_TEXT.fullmatch(conv.name):
                continue
            folder = conv / '.system_generated' / 'logs'
            for name in ('transcript.jsonl', 'transcript_full.jsonl'):
                yield 'antigravity', conv.name, folder / name


def _file_stamp(path):
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    except OSError:
        pass
    return None


@contextmanager
def _decompressed(path):
    try:
        import zstandard
    except ImportError:
        zstandard = None
    if zstandard:
        try:
            with zstandard.open(path, mode='rb') as stream:
                yield stream
        except (zstandard.ZstdError, EOFError) as exc:
            raise OSError('zstd could not read rollout') from exc
        return
    binary = shutil.which('zstd')
    if not binary:
        raise OSError('zstd is unavailable')
    with subprocess.Popen([binary, '-dc', '--', str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            yield proc.stdout
        finally:
            proc.stdout.close()
        if proc.wait():
            raise OSError('zstd could not read rollout')


def _same_prefix(stream, state):
    stream.seek(0)
    if stream.read(len(state.head)) != state.head:
        return False
    stream.seek(state.offset - len(state.tail))
    return stream.read(len(state.tail)) == state.tail


def _trim_file_events(state):
    if len(state.events) > MAX_EVENTS_PER_FILE:
        newest = sorted(state.events, key=lambda key: state.events[key].at, reverse=True)[:MAX_EVENTS_PER_FILE]
        state.events = {key: state.events[key] for key in newest}


def _read_events(stream, host, native, state, cutoff, size=None):
    parser = PARSERS[host]
    for raw in stream:
        end = state.offset + len(raw)
        if not raw.endswith(b'\n') or (size is not None and end > size):
            break
        offset, state.offset = state.offset, end
        if host == 'codex' and not any(marker in raw for marker in CODEX_MARKERS):
            continue
        if host == 'antigravity' and b'"PLANNER_RESPONSE"' not in raw:
            continue
        if host == 'claude' and b'"assistant"' not in raw and b'"cwd"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict):
            parser(row, state, native, offset, cutoff)
            _trim_file_events(state)


def _update_file(path, stamp, host, native, prior, cutoff):
    if path.suffix == '.zst':
        fresh = FileUsage(stamp=stamp)
        with _decompressed(path) as stream:
            _read_events(stream, host, native, fresh, cutoff)
        return fresh
    size = stamp[3]
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if stamp[:2] != (info.st_dev, info.st_ino):
            raise OSError('transcript replaced during scan')
        append = (prior and stamp[:2] == prior.stamp[:2]
                  and size > prior.stamp[3] and _same_prefix(stream, prior))
        state = replace(prior, stamp=stamp, events=prior.events.copy()) if append else FileUsage(stamp=stamp)
        stream.seek(state.offset)
        _read_events(stream, host, native, state, cutoff, size)
        stream.seek(0)
        state.head = stream.read(min(state.offset, 256))
        stream.seek(max(0, state.offset - 256))
        state.tail = stream.read(min(state.offset, 256))
    return state


class SessionRoots:
    def __init__(self):
        self.ids = {}
        self.parents = {}
        self.chains = {}

    def resolve(self, host, native):
        if (host, native) in self.ids:
            return self.ids[host, native]
        canonical = session_hosts.canonical(host, native)
        root = canonical
        fork_at = None
        visited = {root}
        while True:
            if root not in self.parents:
                cli_root = cli_continuations.root_for_child(root, host)
                self.parents[root] = (cli_root, cli_root or teams.root_for_worker_session(root))
            cli_root, parent = self.parents[root]
            if cli_root and root == canonical:
                if cli_root not in self.chains:
                    self.chains[cli_root] = (cli_continuations.get(cli_root) or {}).get('cli_chain') or ()
                forks = [seg['created_at'] for seg in self.chains[cli_root]
                         if seg.get('cli_id') == native and seg.get('mode') == 'fork'
                         and isinstance(seg.get('created_at'), (int, float))]
                # Hooks and fork callbacks can arrive immediately after the first child event.
                fork_at = min(forks) - 2 if forks else None
            if not parent or parent in visited:
                break
            root = parent
            visited.add(root)
        result = (canonical, root, fork_at)
        self.ids[host, native] = result
        return result


@dataclass
class Total:
    counts: list = field(default_factory=lambda: list(ZERO))
    event_count: int = 0

    def add(self, event):
        for index, count in enumerate(event.counts):
            self.counts[index] += count
        self.event_count += 1

    def result(self):
        return dict(zip(FIELDS, self.counts), tokens=sum(self.counts),
                    weighted=_weights(self.counts) / 20, eventCount=self.event_count)


@dataclass
class UsageSession(Total):
    models: set = field(default_factory=set)
    sources: set = field(default_factory=set)
    latest: float = 0

    def record(self, event, source, model):
        self.add(event)
        self.models.add(model)
        self.sources.add(source)
        self.latest = max(self.latest, event.at)


def _share(value, total):
    return value / total if total else 0


def _rank(rows):
    return sorted(rows, key=lambda row: (-row['weighted'], -row['tokens'], row.get('sessionId') or row['id']))


def _model_label(model):
    return '未标注模型' if model == 'unknown' else model


class UsageGroup:
    def __init__(self):
        self.total = Total()
        self.sessions = defaultdict(UsageSession)

    def add(self, event, canonical, root, model):
        self.total.add(event)
        self.sessions[root].record(event, canonical, model)

    def summary(self):
        return dict(self.total.result(), sessionCount=len(self.sessions))

    def rank(self, host, session_info, projects):
        total = self.summary()
        rows = []
        for sid, usage in self.sessions.items():
            task = session_info.get(sid) or {}
            title = task.get('title')
            title = title.strip() if isinstance(title, str) else ''
            activity = task.get('last_activity_at') or task.get('updated_at')
            if not isinstance(activity, (int, float)) or not math.isfinite(activity):
                activity = 0
            path, name = projects[sid]
            row = dict(
                usage.result(), projectId=path or 'unknown', projectName=name, projectPath=path, sessionId=sid, title=title or f'{HOSTS[host]} 会话 {sid[:8]}',
                host=host, rootHost=task.get('provider') or host, navigable=bool(task.get('navigable', bool(task))),
                mergedCount=len(usage.sources | {sid}), models=sorted(usage.models),
                lastActiveAt=max(activity, usage.latest),
            )
            row['weightedShare'] = _share(row['weighted'], total['weighted'])
            row['tokenShare'] = _share(row['tokens'], total['tokens'])
            rows.append(row)
        return _rank(rows)


def _session_projects(sessions, session_info, directories, codex_roots):
    names = {}
    for path, name in (codex_roots or {}).items():
        if _cwd(path) and isinstance(name, str) and name.strip():
            names.setdefault(project_groups.project_root(path), name.strip())
    known_roots = tuple(names)
    paths_by_id = {}
    for sid, usage in sorted(sessions.items()):
        sources = [sid, *sorted(usage.sources - {sid})]
        cwd, label = None, None
        for source in sources:
            task = session_info.get(source) or {}
            cwd = _cwd(task.get('project_root')) or _cwd(task.get('cwd'))
            if cwd:
                label = task.get('project_name')
                break
        if not cwd:
            cwd = next((directories[source] for source in sources if source in directories), None)
        root = project_groups.project_root(cwd, known_roots)
        paths_by_id[sid] = root
        if root and isinstance(label, str) and label.strip() and label != project_groups.FALLBACK_NAME:
            names.setdefault(root, label.strip())
    return {sid: (root, (names.get(root) or Path(root).name or root) if root else '未归属项目')
            for sid, root in paths_by_id.items()}


def _project_rank(sessions, totals):
    projects = {}
    for row in sessions:
        key = row['projectId']
        entry, total = projects.setdefault(key, (
            dict(id=key, name=row['projectName'], path=row['projectPath'], sessionCount=0,
                 mergedCount=0, models=set(), lastActiveAt=0), Total(),
        ))
        entry['sessionCount'] += 1
        entry['mergedCount'] += row['mergedCount']
        entry['models'].update(row['models'])
        entry['lastActiveAt'] = max(entry['lastActiveAt'], row['lastActiveAt'])
        for index, name in enumerate(FIELDS):
            total.counts[index] += row[name]
        total.event_count += row['eventCount']
    rows = []
    for entry, total in projects.values():
        row = dict(entry, **total.result())
        row['models'] = sorted(row['models'])
        row['weightedShare'] = _share(row['weighted'], totals['weighted'])
        row['tokenShare'] = _share(row['tokens'], totals['tokens'])
        rows.append(row)
    return _rank(rows)


class QuotaUsage:
    def __init__(self, *, home=None, codex_root=None, ttl=15):
        self.home = home
        self.codex_root = codex_root
        self.ttl = ttl
        self.lock = threading.Lock()
        self.files = {}
        self.directories = {}
        self.scanned_at = None
        self.windows = {}

    @staticmethod
    def _trim_total_events(files):
        total = sum(len(state.events) for state in files.values())
        if total > MAX_TOTAL_EVENTS:
            oldest = sorted(((event.at, index, key) for index, state in enumerate(files.values())
                             for key, event in state.events.items()), key=lambda item: item[0])
            states = list(files.values())
            for _, index, key in oldest[:total - MAX_TOTAL_EVENTS]:
                del states[index].events[key]

    def memory_stats(self):
        with self.lock:
            return dict(files=len(self.files), total_events=sum(len(state.events) for state in self.files.values()),
                        directories=len(self.directories), windows=len(self.windows))

    def _scan(self, now):
        home = self.home if self.home is not None else Path.home()
        root = self.codex_root if self.codex_root is not None else (
            home / '.codex' / 'sessions' if self.home is not None else paths.SESSIONS_DIR
        )
        cutoff = now - RETENTION
        preferred = {}
        for host, native, path in _candidates(root, home):
            stamp = _file_stamp(path)
            if stamp is None:
                continue
            # Claude agent files can carry independent calls under the parent session.
            key = (host, native, path if host == 'claude' else None)
            score = (path.name == 'transcript.jsonl', stamp[2], path.suffix != '.zst')
            if key not in preferred or score > preferred[key][0]:
                preferred[key] = (score, path, stamp)

        current = {}
        newest_files = sorted(preferred.items(), key=lambda item: (item[1][2][2], str(item[1][1])), reverse=True)
        for (host, native, _), (_, path, stamp) in newest_files[:MAX_CACHED_FILES]:
            if stamp[2] / 1e9 < cutoff:
                continue
            key = (host, native, path)
            prior = self.files.get(key)
            try:
                state = prior if prior and stamp == prior.stamp else _update_file(path, stamp, host, native, prior, cutoff)
            except OSError:
                continue
            state.events = {key: event for key, event in state.events.items() if event.at >= cutoff}
            _trim_file_events(state)
            current[key] = state
            self._trim_total_events(current)
        self.files = current
        agy_workspaces = _antigravity_workspaces(home, {
            native for (host, native, _), state in current.items()
            if host == 'antigravity' and state.events and not state.cwd
        })
        self.directories = {}
        for (host, native, path), state in sorted(
                current.items(), key=lambda item: (item[1].stamp[2], str(item[0][2]))):
            cwd = state.cwd or (agy_workspaces.get(native) if host == 'antigravity' else None)
            if cwd:
                self.directories[session_hosts.canonical(host, native)] = cwd
        self.scanned_at = now
        self.windows.clear()

    def prewarm(self):
        with self.lock:
            if self.scanned_at is None:
                self._scan(time.time())

    def _group(self, now, window, session_info):
        cutoff = now - WINDOWS[window]
        expires = self.scanned_at + self.ttl
        groups = {host: defaultdict(UsageGroup) for host in HOSTS}
        roots = SessionRoots()
        claude = {}
        for (host, native, _), file in self.files.items():
            if not file.events:
                continue
            events = (file.events[step] for step in sorted(file.events)) if host == 'antigravity' else file.events.values()
            canonical, root, fork_at = roots.resolve(host, native)
            fork_at = file.fork_at if file.fork_at is not None else fork_at
            metadata = session_info.get(canonical) or {}
            if root != canonical and not metadata:
                root_task = session_info.get(root) or {}
                if root_task.get('provider', 'codex') == host:
                    metadata = root_task
            # Use the first known step for unlabelled history, then follow the
            # most recent known step so subsequent model changes stay distinct.
            model = file.model or _model(metadata.get('model'))
            for event in events:
                if host == 'antigravity' and event.model:
                    model = event.model
                if fork_at is not None and event.at < fork_at:
                    continue
                if event.at > now:
                    expires = min(expires, event.at)
                    continue
                if event.at < cutoff:
                    continue
                expires = min(expires, event.at + WINDOWS[window])
                label = event.model or model or 'unknown'
                if host == 'claude' and event.identity:
                    # An inline sidechain and a separate agent log can describe
                    # the same request. Prefer the original session and its final snapshot.
                    previous = claude.get(event.identity)
                    if previous is None or (event.original, event.at) >= (previous[0].original, previous[0].at):
                        claude[event.identity] = (event, canonical, root, label)
                    continue
                groups[host]['all'].add(event, canonical, root, label)
                groups[host][label].add(event, canonical, root, label)

        for event, canonical, root, label in claude.values():
            groups['claude']['all'].add(event, canonical, root, label)
            groups['claude'][label].add(event, canonical, root, label)
        return expires, groups

    def report(self, host='codex', window='7d', model='all', *, refresh=False, session_info=None, codex_roots=None, now=None):
        session_info = session_info or {}
        with self.lock:
            now = time.time() if now is None else now
            if refresh or self.scanned_at is None or not 0 <= now - self.scanned_at < self.ttl:
                self._scan(now)
            self.windows = {key: value for key, value in self.windows.items()
                            if key in WINDOWS and value[0] <= now < value[1]}
            cached = self.windows.get(window)
            if cached is None or not cached[0] <= now < cached[1]:
                expires, groups = self._group(now, window, session_info)
                cached = (now, expires, groups)
                self.windows[window] = cached
            _, _, groups = cached
            host_group = groups[host]['all'].summary()
            models = []
            for name, group in groups[host].items():
                if name == 'all':
                    continue
                row = dict(group.summary(), id=name, label=_model_label(name))
                row['weightedShare'] = _share(row['weighted'], host_group['weighted'])
                row['tokenShare'] = _share(row['tokens'], host_group['tokens'])
                models.append(row)

            chosen = groups[host].get(model)
            if chosen is None:
                chosen = UsageGroup()
            project_info = _session_projects(groups[host]['all'].sessions, session_info, self.directories, codex_roots)
            totals = chosen.summary()
            sessions = chosen.rank(host, session_info, project_info)
            return dict(
                ok=True, host=host, window=window, windowHours=WINDOWS[window] // 3600,
                model=model, generatedAt=now,
                hosts=[dict(groups[name]['all'].summary(), id=name, label=label) for name, label in HOSTS.items()],
                models=_rank(models), totals=totals, sessions=sessions, projects=_project_rank(sessions, totals),
                projectHome=str(self.home if self.home is not None else Path.home()),
                weights=WEIGHTS.copy(), notes=list(NOTES),
            )
