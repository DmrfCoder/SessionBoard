"""Unified board CLI continuation store, context handoff builder, and transcript splicer.

Every visible conversation on the board keeps one canonical `root_session_id`.
When the board executes follow-up turns via local CLI (`agy -p`, `claude -p`,
or `codex app-server` fork), any child CLI session IDs are bound to
`root_session_id` here so:
1. Child sessions never appear as duplicate items in the sidebar;
2. Root + child transcripts splice into a single causal timeline without
   duplicating forked history or exposing context-handoff envelopes;
3. Returning to Desktop App injects a one-time summary of unsynced board CLI
   turns via official host hooks (`PreInvocation` / `UserPromptSubmit`), and
   returning to the board after new Desktop App turns syncs the App delta back.
"""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

import session_hosts

HANDOFF_OPEN = '<session-board-context-handoff>\n'
HANDOFF_CLOSE = '\n</session-board-context-handoff>\n\n'
HANDOFF_RE = re.compile(
    r'^\s*(?:<session-board-context-handoff>\s*.*?\s*</session-board-context-handoff>\s*)+',
    re.DOTALL,
)
APP_SYNC_RE = re.compile(
    r'^\s*(?:<session-board-app-sync>\s*.*?\s*</session-board-app-sync>\s*)+',
    re.DOTALL,
)

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS cli_continuations(
  root_session_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  active_cli_id TEXT,
  cli_chain_json TEXT NOT NULL DEFAULT '[]',
  synced_app_count INTEGER NOT NULL DEFAULT 0,
  unsynced_cli_turns_json TEXT NOT NULL DEFAULT '[]',
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cli_child_map(
  child_session_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  child_native_id TEXT NOT NULL,
  root_session_id TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cli_child_root ON cli_child_map(root_session_id);
CREATE INDEX IF NOT EXISTS idx_cli_child_native ON cli_child_map(provider, child_native_id);
'''

_ACTIVE_WHERE = "active_cli_id IS NOT NULL OR cli_chain_json <> '[]' OR unsynced_cli_turns_json <> '[]'"
_cache_lock = threading.Lock()
_child_load_lock = threading.Lock()
_cont_load_lock = threading.Lock()
_write_gen = 0
_domain_gens = {'cont': 0, 'child': 0}
_cache = {'fp': None, 'cont_key': None, 'child_key': None,
          'by_root': {}, 'child_to_root': {}, 'native_to_root': {}}


def _ensure_schema(db):
    tag = 'cli_continuations_domains_v1'
    if session_hosts._is_schema_initialized(tag, session_hosts.DB, conn=db):
        return
    db.executescript(_SCHEMA)
    db.execute('CREATE INDEX IF NOT EXISTS idx_cli_continuations_active '
               'ON cli_continuations(root_session_id) WHERE ' + _ACTIVE_WHERE)
    session_hosts.install_domain_triggers(db, 'cli_continuations', session_hosts.DOMAIN_CLI_CONTINUATIONS)
    session_hosts.install_domain_triggers(db, 'cli_child_map', session_hosts.DOMAIN_CLI_CHILD_MAP)
    session_hosts._mark_schema_initialized(tag, session_hosts.DB, conn=db)


def _writable_db():
    # Retained for older integrations; write paths use the bounded transaction API.
    db = session_hosts.database()
    try:
        _ensure_schema(db)
        return db
    except BaseException:
        db.close()
        raise


def _invalidate_cache(domain=None):
    global _write_gen
    domains = ('cont', 'child') if domain is None else (domain,)
    with _cache_lock:
        if domain is None:
            _write_gen += 1
        _cache['fp'] = None if domain is None else False
        for name in domains:
            _domain_gens[name] += 1
            _cache[name + '_key'] = None
            if name == 'cont':
                _cache['by_root'] = {}
            else:
                _cache['child_to_root'] = {}
                _cache['native_to_root'] = {}
    for name in domains:
        session_hosts.note_local_domain_write(
            session_hosts.DOMAIN_CLI_CONTINUATIONS if name == 'cont' else session_hosts.DOMAIN_CLI_CHILD_MAP)


_SQLITE_IO_ERRORS = (
    'disk i/o error',
    'database or disk is full',
    'unable to open database',
)


def _is_sqlite_io_error(exc):
    msg = str(exc).lower()
    return any(token in msg for token in _SQLITE_IO_ERRORS)


def _pooled_readonly(path):
    from tatai.storage.conn_pool import acquire_connection

    def open_connection():
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3,
                             isolation_level=None, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchall()
            session_hosts._ensure_wal_keeper(path, harden_permissions=True)
            return db
        except BaseException:
            db.close()
            raise
    return acquire_connection(path, readonly=True, mode_tag='domain-ro', open_fn=open_connection)


def _readonly_rows(sql, params=()):
    path = session_hosts.DB
    if not path.is_file():
        return []
    try:
        with closing(_pooled_readonly(path)) as db:
            rows = session_hosts.run_with_busy_backoff(
                lambda: [dict(r) for r in db.execute(sql, params).fetchall()])
        return rows
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if 'no such table' in msg:
            return []
        if _is_sqlite_io_error(exc) or 'readonly' in msg or 'read-only' in msg:
            try:
                uri = f'{path.resolve().as_uri()}?mode=ro&immutable=1'
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    return [dict(r) for r in db.execute(sql, params).fetchall()]
            except (sqlite3.Error, OSError):
                return []
        raise


def _clone_formatted(info):
    if info is None:
        return None
    return {
        'root_session_id': info['root_session_id'],
        'provider': info['provider'],
        'active_cli_id': info['active_cli_id'],
        'cli_chain': [dict(seg) if isinstance(seg, dict) else seg for seg in info['cli_chain']],
        'synced_app_count': info['synced_app_count'],
        'unsynced_cli_turns': [dict(t) if isinstance(t, dict) else t for t in info['unsynced_cli_turns']],
        'updated_at': info['updated_at'],
    }


def _domain_keys():
    path = session_hosts.DB
    fp, revs, ready = session_hosts.domain_revisions(path)
    with _cache_lock:
        return tuple((str(path), session_hosts._db_inode(fp),
                      revs[domain] if domain in ready else fp,
                      _write_gen, _domain_gens[name])
                     for name, domain in (
                         ('cont', session_hosts.DOMAIN_CLI_CONTINUATIONS),
                         ('child', session_hosts.DOMAIN_CLI_CHILD_MAP)))


def continuations_revision():
    """Lightweight revision only: no row scans or snapshot serialization."""
    if not session_hosts.DB.is_file():
        return ('cli-continuations-missing',)
    return _domain_keys()


def _load_domain(name):
    if not session_hosts.DB.is_file():
        with _cache_lock:
            _cache[name + '_key'] = None
            if name == 'cont':
                _cache['by_root'] = {}
            else:
                _cache['child_to_root'] = {}
                _cache['native_to_root'] = {}
        return ({},) if name == 'cont' else ({}, {})
    index = 0 if name == 'cont' else 1
    def cached(key):
        with _cache_lock:
            if _cache[name + '_key'] == key:
                return (_cache['by_root'],) if name == 'cont' else (
                    _cache['child_to_root'], _cache['native_to_root'])
        return None
    key = _domain_keys()[index]
    hit = cached(key)
    if hit is not None:
        return hit
    lock = _cont_load_lock if name == 'cont' else _child_load_lock
    with lock:
        key = _domain_keys()[index]
        hit = cached(key)
        if hit is not None:
            return hit
        if name == 'cont':
            rows = _readonly_rows('SELECT * FROM cli_continuations WHERE ' + _ACTIVE_WHERE)
            by_root = {}
            for row in rows:
                info = _format_row(row)
                if info and info['root_session_id']:
                    by_root[info['root_session_id']] = info
            updates = {'by_root': by_root}
            result = (by_root,)
        else:
            rows = _readonly_rows('SELECT child_session_id, provider, child_native_id, root_session_id FROM cli_child_map')
            by_sid, by_native = {}, {}
            for row in rows:
                csid, rsid = row['child_session_id'], row['root_session_id']
                if csid and rsid and csid != rsid:
                    by_sid[csid] = rsid
                    by_native[(row['provider'], row['child_native_id'])] = rsid
                    by_native[(None, row['child_native_id'])] = rsid
            updates = {'child_to_root': by_sid, 'native_to_root': by_native}
            result = (by_sid, by_native)
        after_key = _domain_keys()[index]
        if after_key == key:
            with _cache_lock:
                # A local write may invalidate between the probe and this lock.
                if key[-2:] == (_write_gen, _domain_gens[name]):
                    _cache.update(updates)
                    _cache[name + '_key'] = key
        return result


def _load_snapshot():
    if not session_hosts.DB.is_file():
        with _cache_lock:
            _cache.update(fp=None, cont_key=None, child_key=None,
                          by_root={}, child_to_root={}, native_to_root={})
        return {}, {}, {}
    with _cache_lock:
        if _cache['fp'] is None:
            _cache['cont_key'] = _cache['child_key'] = None
    before = _domain_keys()
    by_root, = _load_domain('cont')
    by_sid, by_native = _load_domain('child')
    after = _domain_keys()
    if before == after:
        with _cache_lock:
            _cache['fp'] = after
    return by_root, by_sid, by_native


def _refresh_child_cache():
    by_sid, by_native = _load_domain('child')
    return dict(by_sid), dict(by_native)


def all_child_ids():
    by_sid, _ = _load_domain('child')
    return set(by_sid)


def all_continuations():
    by_root, = _load_domain('cont')
    return {sid: _clone_formatted(info) for sid, info in by_root.items()}


def root_for_child(identifier, provider=None):
    if not isinstance(identifier, str) or not identifier:
        return None
    by_sid, by_native = _load_domain('child')
    if identifier in by_sid:
        return by_sid[identifier]
    if provider:
        hit = by_native.get((provider, identifier))
        if hit:
            return hit
        try:
            canon = session_hosts.canonical(provider, identifier)
            if canon in by_sid:
                return by_sid[canon]
        except ValueError:
            pass
    return by_native.get((None, identifier))


def _parse_json_list(raw):
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except ValueError:
        return []


def _format_row(row):
    if not row:
        return None
    return {
        'root_session_id': row['root_session_id'],
        'provider': row['provider'],
        'active_cli_id': row['active_cli_id'],
        'cli_chain': _parse_json_list(row['cli_chain_json']),
        'synced_app_count': int(row['synced_app_count'] or 0),
        'unsynced_cli_turns': _parse_json_list(row['unsynced_cli_turns_json']),
        'updated_at': float(row['updated_at'] or 0.0),
    }


def get(root_session_id):
    """Read continuation state for `root_session_id` without creating the database."""
    if not root_session_id:
        return None
    by_root, = _load_domain('cont')
    return _clone_formatted(by_root.get(root_session_id))


def active_native_id(root_session_id, fallback_native_id=None):
    """Return the active CLI native session ID if bound, else `fallback_native_id`."""
    info = get(root_session_id)
    if info and isinstance(info.get('active_cli_id'), str) and info['active_cli_id']:
        return info['active_cli_id']
    return fallback_native_id


def bind_child(root_session_id, provider, child_native_id, *, fork_msg_count=0,
               app_anchor_count=0, mode='fork', cwd=None):
    """Bind a child CLI session to `root_session_id` and record its splice anchor."""
    if not root_session_id or not child_native_id:
        raise ValueError('missing session id for continuation binding')
    child_sid = session_hosts.register(provider, child_native_id, cwd)
    now = time.time()
    with session_hosts.write_database(ensure_schema=_ensure_schema) as db:
        prior = db.execute('SELECT * FROM cli_continuations WHERE root_session_id=?',
                           (root_session_id,)).fetchone()
        chain = _parse_json_list(prior['cli_chain_json']) if prior else []
        synced = int(prior['synced_app_count'] or 0) if prior else 0
        unsynced = prior['unsynced_cli_turns_json'] if prior else '[]'
        anchor = max(0, int(app_anchor_count))
        fork_at = max(0, int(fork_msg_count))
        last = chain[-1] if chain else None
        if last and last.get('cli_id') == child_native_id and last.get('child_end_msg') is None:
            if last.get('mode') == 'hook':
                last['app_anchor_count'] = max(int(last.get('app_anchor_count') or 0), anchor)
                last['fork_msg_count'] = max(int(last.get('fork_msg_count') or 0), fork_at)
                if mode != 'hook':
                    last['mode'] = mode
            elif last.get('app_anchor_count') != anchor:
                chain.append({
                    'cli_id': child_native_id,
                    'child_session_id': child_sid,
                    'fork_msg_count': fork_at,
                    'child_end_msg': None,
                    'app_anchor_count': anchor,
                    'mode': mode,
                    'created_at': now,
                })
        else:
            chain.append({
                'cli_id': child_native_id,
                'child_session_id': child_sid,
                'fork_msg_count': fork_at,
                'child_end_msg': None,
                'app_anchor_count': anchor,
                'mode': mode,
                'created_at': now,
            })
        synced = max(synced, anchor)
        db.execute(
            'INSERT INTO cli_continuations(root_session_id, provider, active_cli_id, cli_chain_json, '
            'synced_app_count, unsynced_cli_turns_json, updated_at) VALUES(?,?,?,?,?,?,?) '
            'ON CONFLICT(root_session_id) DO UPDATE SET provider=excluded.provider, '
            'active_cli_id=excluded.active_cli_id, cli_chain_json=excluded.cli_chain_json, '
            'synced_app_count=excluded.synced_app_count, updated_at=excluded.updated_at',
            (root_session_id, provider, child_native_id, json.dumps(chain, ensure_ascii=False),
             synced, unsynced, now),
        )
        if child_sid != root_session_id:
            db.execute(
                'INSERT INTO cli_child_map(child_session_id, provider, child_native_id, root_session_id, created_at) '
                'VALUES(?,?,?,?,?) ON CONFLICT(child_session_id) DO UPDATE SET root_session_id=excluded.root_session_id',
                (child_sid, provider, child_native_id, root_session_id, now),
            )
        saved = db.execute('SELECT * FROM cli_continuations WHERE root_session_id=?',
                           (root_session_id,)).fetchone()
    _invalidate_cache('cont')
    if child_sid != root_session_id:
        _invalidate_cache('child')
    return _format_row(saved)


def record_delta_segment(root_session_id, provider, child_native_id, *,
                         current_child_msg_count, new_app_count):
    """Advance an existing CLI continuation across newly added Desktop App messages."""
    now = time.time()
    child_sid = session_hosts.canonical(provider, child_native_id)
    with session_hosts.write_database(ensure_schema=_ensure_schema) as db:
        prior = db.execute('SELECT * FROM cli_continuations WHERE root_session_id=?',
                           (root_session_id,)).fetchone()
        chain = _parse_json_list(prior['cli_chain_json']) if prior else []
        unsynced = prior['unsynced_cli_turns_json'] if prior else '[]'
        child_offset = max(0, int(current_child_msg_count))
        anchor = max(0, int(new_app_count))
        if chain and chain[-1].get('cli_id') == child_native_id and chain[-1].get('child_end_msg') is None:
            chain[-1]['child_end_msg'] = child_offset
        chain.append({
            'cli_id': child_native_id,
            'child_session_id': child_sid,
            'fork_msg_count': child_offset,
            'child_end_msg': None,
            'app_anchor_count': anchor,
            'mode': 'handoff_delta',
            'created_at': now,
        })
        db.execute(
            'INSERT INTO cli_continuations(root_session_id, provider, active_cli_id, cli_chain_json, '
            'synced_app_count, unsynced_cli_turns_json, updated_at) VALUES(?,?,?,?,?,?,?) '
            'ON CONFLICT(root_session_id) DO UPDATE SET active_cli_id=excluded.active_cli_id, '
            'cli_chain_json=excluded.cli_chain_json, synced_app_count=excluded.synced_app_count, '
            'updated_at=excluded.updated_at',
            (root_session_id, provider, child_native_id, json.dumps(chain, ensure_ascii=False),
             anchor, unsynced, now),
        )
        saved = db.execute('SELECT * FROM cli_continuations WHERE root_session_id=?',
                           (root_session_id,)).fetchone()
    _invalidate_cache('cont')
    return _format_row(saved)


def advance_synced_app_count(root_session_id, provider, app_count):
    """Never create placeholders or write unchanged counts."""
    count = max(0, int(app_count))
    prior = get(root_session_id)
    if prior is None or count <= prior['synced_app_count']:
        return
    with session_hosts.write_database(ensure_schema=_ensure_schema) as db:
        changed = db.execute(
            'UPDATE cli_continuations SET synced_app_count=?, updated_at=? '
            'WHERE root_session_id=? AND synced_app_count<? AND (' + _ACTIVE_WHERE + ')',
            (count, time.time(), root_session_id, count)).rowcount
    if changed:
        _invalidate_cache('cont')


def record_completed_cli_turn(root_session_id, provider, *, prompt, summary='', files=None, cli_id=None):
    """Queue a completed board CLI turn summary so Desktop App learns about it on next prompt."""
    clean_p = strip_handoff(prompt or '').strip()[:2000]
    clean_s = (summary or '').strip()[:4000]
    clean_files = [str(f)[:300] for f in (files or []) if isinstance(f, (str, Path))][:25]
    if not clean_p and not clean_s:
        return
    now = time.time()
    entry = {'at': now, 'prompt': clean_p, 'summary': clean_s, 'files': clean_files}
    if cli_id:
        entry['cli_id'] = str(cli_id)
    with session_hosts.write_database(ensure_schema=_ensure_schema) as db:
        prior = db.execute('SELECT * FROM cli_continuations WHERE root_session_id=?',
                           (root_session_id,)).fetchone()
        turns = _parse_json_list(prior['unsynced_cli_turns_json']) if prior else []
        turns.append(entry)
        turns = turns[-20:]
        if prior:
            db.execute(
                'UPDATE cli_continuations SET unsynced_cli_turns_json=?, active_cli_id=COALESCE(?, active_cli_id), '
                'updated_at=? WHERE root_session_id=?',
                (json.dumps(turns, ensure_ascii=False), cli_id, now, root_session_id),
            )
        else:
            db.execute(
                'INSERT INTO cli_continuations(root_session_id, provider, active_cli_id, cli_chain_json, '
                'synced_app_count, unsynced_cli_turns_json, updated_at) VALUES(?,?,?,?,0,?,?)',
                (root_session_id, provider, cli_id, '[]', json.dumps(turns, ensure_ascii=False), now),
            )
    _invalidate_cache('cont')


def _format_unsynced_turns(turns):
    if not turns:
        return None
    lines = [
        '<session-board-app-sync>',
        f'【会话看板同步】在你上次于桌面端发言之后，用户已在 SessionBoard 看板通过本机 CLI 完成了 {len(turns)} 轮续写，工作区代码与文件已包含这些最新改动，请在此基础上无缝衔接：',
    ]
    md_lines = [f'📱 **看板期间已完成 {len(turns)} 轮 CLI 续写**（最新改动已自动同步至当前上下文）']
    for idx, item in enumerate(turns, 1):
        when = ''
        if isinstance(item.get('at'), (int, float)):
            when = datetime.fromtimestamp(item['at']).strftime('%H:%M')
        prompt = (item.get('prompt') or '（无文本指令）').replace('\n', ' ')
        summary = (item.get('summary') or '').strip()
        files = item.get('files') or []
        head = f'{idx}. [{when}] 看板指令：{prompt[:300]}' if when else f'{idx}. 看板指令：{prompt[:300]}'
        lines.append(head)
        if files:
            lines.append('   涉及文件：' + ', '.join(files[:12]))
        if summary:
            lines.append('   执行结论：' + summary[:1200])
        short_summary = summary.splitlines()[0][:120] if summary else '已执行完成'
        md_lines.append(f'- **第 {idx} 轮**' + (f'（{when}）' if when else '') + f'：`{prompt[:60]}` → {short_summary}')
    lines.append('</session-board-app-sync>')
    return {
        'count': len(turns),
        'system_message': '\n'.join(lines),
        'user_markdown': '\n'.join(md_lines),
    }


def peek_unsynced_for_app(root_session_id):
    """Format pending CLI turns without clearing them (for CLI re-fork before App consumed them)."""
    info = get(root_session_id)
    if not info or not info['unsynced_cli_turns']:
        return None
    return _format_unsynced_turns(info['unsynced_cli_turns'])


def consume_unsynced_for_app(root_session_id):
    """Atomically pop and format unsynced board CLI turns for injection into Desktop App."""
    if not session_hosts.DB.is_file():
        return None
    with session_hosts.write_database(ensure_schema=_ensure_schema) as db:
        try:
            prior = db.execute('SELECT * FROM cli_continuations WHERE root_session_id=?',
                               (root_session_id,)).fetchone()
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc).lower():
                return None
            raise
        turns = _parse_json_list(prior['unsynced_cli_turns_json']) if prior else []
        if not turns:
            return None
        db.execute("UPDATE cli_continuations SET unsynced_cli_turns_json='[]', updated_at=? WHERE root_session_id=?",
                   (time.time(), root_session_id))
    _invalidate_cache('cont')
    return _format_unsynced_turns(turns)


def wrap_with_handoff(handoff_text, user_prompt):
    if not handoff_text or not handoff_text.strip():
        return user_prompt
    return f'{HANDOFF_OPEN}{handoff_text.strip()}{HANDOFF_CLOSE}{user_prompt}'


def strip_handoff(text):
    """Remove internal `<session-board-context-handoff>` / `<session-board-app-sync>` envelopes."""
    if not isinstance(text, str):
        return text
    cleaned = HANDOFF_RE.sub('', text)
    cleaned = APP_SYNC_RE.sub('', cleaned)
    return cleaned


def build_antigravity_handoff(root_session_id, *, cwd, root_transcript_path, root_messages, data_dir=None):
    """Write a structured Markdown handoff file and return the inline handoff block for `agy -p`."""
    base_dir = Path(data_dir) if data_dir else session_hosts.DATA_DIR
    handoffs_dir = base_dir / 'handoffs'
    handoffs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    handoff_file = handoffs_dir / f'{root_session_id}.md'

    visible = [m for m in (root_messages or []) if isinstance(m, dict) and (m.get('text') or m.get('images'))]
    earlier = visible[:-10] if len(visible) > 10 else []
    recent = visible[-10:] if len(visible) > 10 else visible

    md_parts = [
        '# Antigravity 桌面会话上下文交接档案',
        f'- 工作目录：`{cwd or "未指定"}`',
    ]
    if root_transcript_path:
        md_parts.append(f'- 原桌面会话完整记录文件（只读，如需回溯早期细节可用 `read_file` 查阅）：`{root_transcript_path}`')
    if earlier:
        md_parts.append('\n## 较早对话摘要')
        for item in earlier[-30:]:
            role = '用户' if item.get('role') == 'user' else ('工具步骤' if item.get('phase') == 'commentary' else '助手结论')
            snippet = ' '.join((item.get('text') or '').split())[:260]
            if snippet:
                md_parts.append(f'- **{role}**：{snippet}')
    if recent:
        md_parts.append('\n## 最近完整对话记录')
        for item in recent:
            role = '用户' if item.get('role') == 'user' else ('助手过程' if item.get('phase') == 'commentary' else '助手回复')
            body = (item.get('text') or '').strip()[:3000]
            if body:
                md_parts.append(f'### {role}\n{body}')

    full_md = '\n\n'.join(md_parts)[:90000] + '\n'
    tmp = handoff_file.with_suffix('.tmp.md')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        out.write(full_md)
    os.replace(tmp, handoff_file)

    inline = [
        '这是一条来自 SessionBoard 看板的续写请求，承接用户在桌面端 Antigravity 的同一会话。',
        f'当前项目目录：{cwd or "当前目录"}',
        f'详细交接档案文件：{handoff_file}（如需查阅更早上下文或原记录 {root_transcript_path or ""}，可按需调用 read_file 读取，不要修改原记录文件）。',
    ]
    if earlier:
        inline.append(f'较早共有 {len(earlier)} 条历史步骤已归档至上述交接文件。以下为最近对话上下文：')
    elif recent:
        inline.append('以下为桌面端原会话已有的对话上下文：')
    budget = 14000
    used = 0
    for item in recent:
        role = '【用户】' if item.get('role') == 'user' else ('【助手过程】' if item.get('phase') == 'commentary' else '【助手回复】')
        limit = 600 if item.get('phase') == 'commentary' else 2400
        body = (item.get('text') or '').strip()[:limit]
        if not body:
            continue
        piece = f'{role}\n{body}'
        if used + len(piece) > budget:
            break
        inline.append(piece)
        used += len(piece)
    inline.append('请直接基于以上上下文继续处理下方的用户追问，若遇到需要用户做业务选择的决策可调用 ask_question。')
    return '\n\n'.join(inline), handoff_file


def build_app_delta_handoff(new_app_messages):
    """Format newly added Desktop App messages since the last board CLI turn."""
    items = [m for m in (new_app_messages or []) if isinstance(m, dict) and (m.get('text') or '').strip()]
    if not items:
        return ''
    lines = ['用户在桌面端原会话中刚刚补充了以下新对话轮次，请结合这些最新进展回答下方追问：']
    for item in items[-12:]:
        if item.get('phase') == 'commentary':
            continue
        role = '【桌面端用户】' if item.get('role') == 'user' else '【桌面端助手】'
        lines.append(f"{role}\n{(item.get('text') or '').strip()[:2500]}")
    return '\n\n'.join(lines)


def splice_segments(root_messages, segment_pairs):
    """Deterministically splice CLI continuation segments into `root_messages` at `app_anchor_count`."""
    if not segment_pairs:
        return list(root_messages)
    merged = []
    cursor = 0
    ordered = sorted(
        enumerate(segment_pairs),
        key=lambda item: (int(item[1][0].get('app_anchor_count') or 0), item[0]),
    )
    for _idx, (seg, seg_msgs) in ordered:
        anchor = max(cursor, min(len(root_messages), int(seg.get('app_anchor_count') or 0)))
        if anchor > cursor:
            merged.extend(root_messages[cursor:anchor])
            cursor = anchor
        for msg in seg_msgs:
            tagged = dict(msg)
            tagged['via_cli'] = True
            if tagged.get('role') == 'user':
                tagged['from_board'] = True
            merged.append(tagged)
    if cursor < len(root_messages):
        merged.extend(root_messages[cursor:])
    return merged
