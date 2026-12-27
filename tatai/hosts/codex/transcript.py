"""Codex rollouts: reading the JSONL session files and turning them into the board's transcript."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time

from app_native_bridge import delegated_prompt
import cli_continuations
from inline_images import capture_images

from tatai import paths
from tatai.core.ids import SESSION_ID_RE
from tatai.core.hook_protocol import extract_leading_request_id
from tatai.core.prompts import (
    BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, REPLY_STYLE_START, SESSION_REFS_START,
    VISUAL_GUIDANCE_START, editable_prompt,
    extract_referenced_sessions, presented_prompt,
)
from tatai.core.transcript_cache import (
    _session_transcript_lock,
    get_formatted_transcript,
    iter_transcript_lines,
    publish_transcript_images,
    put_formatted_transcript,
    transcript_file_cache,
    transcript_file_replaced,
    transcript_file_stamp,
    transcript_metrics_version,
)
from tatai.core.turn_metrics import attach_turn_metrics, subtract_usage
from tatai.hosts.origins import apply_session_origin

_MAX_TOOL_SUMMARY = 160
_MAX_TOOL_STEPS = 30
_APPLY_PATCH_FILE_RE = re.compile(r'^\*{3}\s+(?:Update|Add|Delete)\s+File:\s*(.+)$', re.MULTILINE)
_TOOL_KIND_MAP = {
    'command': {'bash', 'exec_command', 'shell', 'shell_command', 'run_command', 'write_stdin', 'send_command_input', 'command_status', 'container.exec', 'terminal'},
    'read': {'read', 'read_file', 'view_file', 'view_file_outline', 'view_code_item', 'list_dir', 'ls', 'open_file', 'read_resource', 'list_resources', 'read_terminal'},
    'edit': {'edit', 'edit_file', 'write', 'write_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content', 'apply_patch', 'multiedit', 'notebookedit', 'create_file', 'delete_file'},
    'search': {'grep', 'glob', 'grep_search', 'find_by_name', 'find_files', 'ripgrep', 'search_files', 'search_code'},
    'web': {'web_search', 'websearch', 'webfetch', 'search_web', 'read_url_content', 'open_browser_url', 'browser_subagent', 'fetch_url'},
    'agent': {'agent', 'task', 'invoke_subagent', 'subagent', 'swarm', 'spawn_agent', 'send_message', 'manage_task', 'manage_subagents', 'schedule'},
    'question': {'ask_question', 'askuserquestion', 'request_user_input', 'request_user_input_async'},
}


def _clean_one_line(value, limit=_MAX_TOOL_SUMMARY):
    if not isinstance(value, str):
        return ''
    first = next((line.strip() for line in value.splitlines() if line.strip()), '')
    compact = ' '.join(first.split())
    if len(compact) <= limit:
        return compact
    return compact[:limit - 1].rstrip() + '…'


def _short_path(value):
    if not isinstance(value, str):
        return ''
    text = value.strip()
    if not text:
        return ''
    if '/' in text:
        return Path(text).name or text
    return text


def _codex_tool_kind(name):
    low = (name or '').strip().lower()
    if '.' in low and not low.startswith('container.'):
        low = low.rsplit('.', 1)[-1]
    for kind, names in _TOOL_KIND_MAP.items():
        if low in names:
            return kind
    return 'tool'


def _summarize_patch_files(raw_text):
    files = []
    for match in _APPLY_PATCH_FILE_RE.finditer(raw_text):
        item = _short_path(match.group(1))
        if item and item not in files:
            files.append(item)
    if not files:
        return ''
    shown = ', '.join(files[:4])
    if len(files) > 4:
        shown += f' 等 {len(files)} 个文件'
    return _clean_one_line(shown)


def _summarize_codex_args(name, args):
    if isinstance(args, str):
        stripped = args.strip()
        if not stripped:
            return ''
        if name == 'apply_patch' or '*** Begin Patch' in stripped:
            patched = _summarize_patch_files(stripped)
            if patched:
                return patched
        if stripped.startswith('{') and stripped.endswith('}'):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return _summarize_codex_args(name, parsed)
            except ValueError:
                pass
        return _clean_one_line(stripped)
    if not isinstance(args, dict):
        return ''
    for key in ('cmd', 'command', 'shell_command'):
        val = args.get(key)
        if isinstance(val, list):
            joined = ' '.join(str(part) for part in val if part is not None).strip()
            if joined:
                return _clean_one_line(joined)
        elif isinstance(val, str) and val.strip():
            return _clean_one_line(val)
    for key in ('patch', 'input'):
        val = args.get(key)
        if isinstance(val, str) and ('*** Begin Patch' in val or '*** Update File:' in val or '*** Add File:' in val or '*** Delete File:' in val):
            patched = _summarize_patch_files(val)
            if patched:
                return patched
    for key in ('file_path', 'path', 'target_file', 'file', 'filename', 'directory', 'dir_path'):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_one_line(_short_path(val))
    for key in ('pattern', 'query', 'q', 'url', 'description', 'prompt', 'message', 'title'):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_one_line(val)
    for key in ('workdir', 'cwd'):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_one_line(_short_path(val))
    for val in args.values():
        if isinstance(val, str) and val.strip():
            return _clean_one_line(val)
    return ''


def _codex_tool_step(payload):
    ptype = payload.get('type')
    if ptype == 'web_search_call':
        action = payload.get('action') if isinstance(payload.get('action'), dict) else {}
        summary = _clean_one_line(action.get('query') or action.get('url') or '')
        return {'name': 'web_search', 'kind': 'web', 'summary': summary, 'count': 1}
    if ptype == 'function_call':
        name = payload.get('name')
        if not isinstance(name, str) or not name.strip():
            return None
        clean_name = name.strip()[:64]
        summary = _summarize_codex_args(clean_name, payload.get('arguments'))
        return {'name': clean_name, 'kind': _codex_tool_kind(clean_name), 'summary': summary, 'count': 1}
    if ptype == 'custom_tool_call':
        name = payload.get('name')
        if not isinstance(name, str) or not name.strip():
            return None
        clean_name = name.strip()[:64]
        summary = _summarize_codex_args(clean_name, payload.get('input'))
        return {'name': clean_name, 'kind': _codex_tool_kind(clean_name), 'summary': summary, 'count': 1}
    return None


def _merge_tool_step(steps, step):
    if not step:
        return
    key = (step['name'], step['kind'], step['summary'])
    for existing in steps:
        if (existing['name'], existing['kind'], existing['summary']) == key:
            existing['count'] = int(existing.get('count') or 1) + int(step.get('count') or 1)
            return
    if len(steps) < _MAX_TOOL_STEPS:
        steps.append(dict(step))


def is_subagent_meta(payload):
    source = payload.get('source')
    return payload.get('thread_source') == 'subagent' or (isinstance(source, dict) and 'subagent' in source)


def rollout_time(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (AttributeError, TypeError, ValueError):
        return None


def rollout_title(payload):
    text = editable_prompt(message_text(payload))
    if text.strip():
        return text.strip().splitlines()[0].strip()[:120]
    return None


def message_text(payload):
    """Keep the visible user text, not injected app or project context."""
    role = payload.get('role')
    parts = []
    for part in payload.get('content', []):
        if not isinstance(part, dict):
            continue
        kind = part.get('type')
        if role == 'user' and kind != 'input_text' or (role == 'assistant' and kind != 'output_text'):
            continue
        value = part.get('text')
        if not isinstance(value, str):
            continue
        value = value.strip()
        if role == 'user':
            if value.startswith(('<recommended_plugins>', '# AGENTS.md instructions', '<environment_context>', '<in-app-browser-context', '<session-board-app-sync>')):
                continue
            if value == '</image>' or re.fullmatch('<image name=.* path="[^"]+">', value):
                continue
            if '## My request:' in value:
                value = value.split('## My request:', 1)[1].strip()
            value = cli_continuations.strip_handoff(value).strip()
        if value:
            parts.append(value)
    return '\n\n'.join(parts)


_CODEX_CLI_USER_MARKERS = (
    REPLY_LANGUAGE_NOTE,
    BOARD_IMAGES_MARKER,
    SESSION_REFS_START,
    VISUAL_GUIDANCE_START,
    REPLY_STYLE_START,
    '<待确认的用户需求>',
    '<session-board-context-handoff>',
)


def _copy_codex_items(entry):
    file_source = entry.get('file_source')
    out = []
    for item in entry['items']:
        copied = dict(item, _file_source=file_source)
        if item.get('tool_steps'):
            copied['tool_steps'] = [dict(step) for step in item['tool_steps']]
        if isinstance(item.get('_codex_turn_metrics'), dict):
            cm = dict(item['_codex_turn_metrics'])
            if isinstance(cm.get('usage'), dict):
                cm['usage'] = dict(cm['usage'])
            copied['_codex_turn_metrics'] = cm
        out.append(copied)
    return out


_CODEX_CONTEXT_FIELDS = ('context_tokens', 'context_limit', 'compaction_count', 'last_compaction_at')


def codex_context_limit(info=None, model=None):
    """Resolve Codex context window from rollout `model_context_window` or model name fallback."""
    if isinstance(info, dict):
        win = info.get('model_context_window')
        if isinstance(win, int) and not isinstance(win, bool) and win > 0:
            return win
    low = model.strip().lower() if isinstance(model, str) else ''
    if low:
        if 'gemini' in low:
            return 950_000
        if 'gpt-6.2-sol' in low or 'gpt-6.1-terra' in low:
            return 475_000
        if 'gpt-6.2-astra' in low or 'gpt-6-sol' in low:
            return 258_400
        if 'gpt-5' in low or 'codex' in low:
            return 272_000
    return 200_000


def update_codex_context_stats(stats, record, when=None):
    """Update Codex `context_tokens`, `context_limit`, `compaction_count`, and `last_compaction_at` in `stats`."""
    if not isinstance(stats, dict) or not isinstance(record, dict):
        return
    kind = record.get('type')
    if kind == 'compacted':
        stats['compaction_count'] = int(stats.get('compaction_count') or 0) + 1
        if when is not None:
            stats['last_compaction_at'] = when
        return
    payload = record.get('payload')
    if not isinstance(payload, dict):
        return
    if kind == 'turn_context':
        model = payload.get('model')
        if isinstance(model, str) and model.strip():
            stats['model'] = model.strip()
            if not stats.get('_context_limit_from_info') and stats.get('context_limit'):
                stats['context_limit'] = codex_context_limit(None, stats['model'])
        return
    if kind == 'event_msg' and payload.get('type') == 'token_count':
        info = payload.get('info')
        if not isinstance(info, dict):
            return
        last_usage = info.get('last_token_usage')
        if isinstance(last_usage, dict):
            # In Codex, `cached_input_tokens` is already included in `input_tokens`; do not double-count.
            ctx_in = last_usage.get('input_tokens')
            if isinstance(ctx_in, int) and not isinstance(ctx_in, bool) and ctx_in > 0:
                stats['context_tokens'] = ctx_in
                stats.setdefault('compaction_count', 0)
        win = info.get('model_context_window')
        if isinstance(win, int) and not isinstance(win, bool) and win > 0:
            stats['context_limit'] = win
            stats['_context_limit_from_info'] = True
        elif not stats.get('context_limit'):
            stats['context_limit'] = codex_context_limit(None, stats.get('model'))


def _sync_codex_file_entry(board, cache_key, path):
    """Incrementally parse raw Codex rollout items into the file cache entry."""
    if path is None:
        return None
    file_caches = transcript_file_cache(board, '_codex_file_caches')
    entry = file_caches.get(cache_key)
    if entry is None or entry['path'] != path:
        entry = {
            'path': path, 'offset': 0, 'items': [], 'file_source': None,
            'turn_source': None, 'originator': None, 'source': None, 'gen': 1,
            'total_usage': None, 'turn_baseline': None, 'turn_started_at': None,
            'turn_usage': None, 'turn_first_call_usage': None, 'turn_duration_ms': None, 'turn_last_asst_idx': None,
            'model': None, 'context_tokens': None, 'context_limit': None,
            'compaction_count': 0, 'last_compaction_at': None, '_context_limit_from_info': False,
        }
    try:
        stamp = transcript_file_stamp(path)
    except OSError:
        return entry
    if entry.get('file_stamp') == stamp and not entry.get('retry_read'):
        return entry
    file_caches.pop(cache_key, None)
    if transcript_file_replaced(entry.get('file_stamp'), stamp, entry['offset']):
        entry.update(
            offset=0, items=[], file_source=None, turn_source=None,
            originator=None, source=None, total_usage=None,
            turn_baseline=None, turn_started_at=None, turn_usage=None, turn_first_call_usage=None,
            turn_duration_ms=None, turn_last_asst_idx=None,
            model=None, context_tokens=None, context_limit=None,
            compaction_count=0, last_compaction_at=None, _context_limit_from_info=False,
        )
        entry['gen'] = entry.get('gen', 0) + 1
    initial_offset = entry['offset']
    try:
        for current_offset, raw in iter_transcript_lines(path, initial_offset, stamp[2]):
            entry['offset'] = current_offset + len(raw)
            try:
                record = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            when = rollout_time(record.get('timestamp'))
            kind = record.get('type')
            if kind == 'compacted':
                update_codex_context_stats(entry, record, when)
                continue
            payload = record.get('payload') or {}
            if not isinstance(payload, dict):
                continue
            if kind == 'session_meta':
                if not is_subagent_meta(payload) and entry.get('file_source') is None:
                    originator = payload.get('originator')
                    source = payload.get('source')
                    if isinstance(originator, str) and originator.strip():
                        entry['originator'] = originator.strip()
                        entry['file_source'] = 'app' if originator.strip() == 'Codex Desktop' else 'cli'
                    if isinstance(source, str) and source.strip():
                        entry['source'] = source.strip()
                        if entry.get('file_source') is None and source == 'vscode':
                            entry['file_source'] = 'app'
                continue
            if kind == 'turn_context':
                update_codex_context_stats(entry, record, when)
                continue
            if kind == 'event_msg':
                ev_type = payload.get('type')
                update_codex_context_stats(entry, record, when)
                if ev_type == 'task_started':
                    entry['turn_baseline'] = dict(entry['total_usage']) if isinstance(entry.get('total_usage'), dict) else {}
                    entry['turn_started_at'] = when
                    entry['turn_usage'] = None
                    entry['turn_first_call_usage'] = None
                    entry['turn_duration_ms'] = None
                    entry['turn_last_asst_idx'] = None
                elif ev_type == 'token_count':
                    total_u = (payload.get('info') or {}).get('total_token_usage')
                    if isinstance(total_u, dict):
                        entry['total_usage'] = dict(total_u)
                        if entry.get('turn_baseline') is not None:
                            delta_u = subtract_usage(total_u, entry['turn_baseline'], codex_style=True)
                            if delta_u is not None:
                                if entry.get('turn_first_call_usage') is None and sum(
                                    delta_u.get(key, 0) for key in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens')
                                ) > 0:
                                    entry['turn_first_call_usage'] = {
                                        'first_call_input_tokens': delta_u['input_tokens'],
                                        'first_call_cache_read_tokens': delta_u['cache_read_tokens'],
                                    }
                                    if delta_u['cache_write_tokens'] > 0:
                                        entry['turn_first_call_usage']['first_call_cache_write_tokens'] = delta_u['cache_write_tokens']
                                delta_u.update(entry.get('turn_first_call_usage') or {})
                                entry['turn_usage'] = delta_u
                                asst_idx = entry.get('turn_last_asst_idx')
                                if isinstance(asst_idx, int) and 0 <= asst_idx < len(entry['items']):
                                    cur_m = dict(entry['items'][asst_idx].get('_codex_turn_metrics') or {})
                                    cur_m['usage'] = dict(delta_u)
                                    if entry.get('turn_started_at') is not None:
                                        cur_m['started_at'] = entry['turn_started_at']
                                    entry['items'][asst_idx]['_codex_turn_metrics'] = cur_m
                elif ev_type in {'task_complete', 'turn_aborted'}:
                    dur = payload.get('duration_ms')
                    if not isinstance(dur, (int, float)) and isinstance(entry.get('turn_started_at'), float) and when is not None:
                        dur = max(0, round((when - entry['turn_started_at']) * 1000))
                    if isinstance(dur, (int, float)) and dur >= 0:
                        entry['turn_duration_ms'] = round(dur)
                    asst_idx = entry.get('turn_last_asst_idx')
                    if isinstance(asst_idx, int) and 0 <= asst_idx < len(entry['items']):
                        cur_m = dict(entry['items'][asst_idx].get('_codex_turn_metrics') or {})
                        if entry.get('turn_started_at') is not None:
                            cur_m['started_at'] = entry['turn_started_at']
                        if entry.get('turn_duration_ms') is not None:
                            cur_m['duration_ms'] = entry['turn_duration_ms']
                        if isinstance(entry.get('turn_usage'), dict):
                            cur_m['usage'] = dict(entry['turn_usage'])
                        if cur_m:
                            entry['items'][asst_idx]['_codex_turn_metrics'] = cur_m
                        if ev_type == 'task_complete':
                            last_item = entry['items'][asst_idx]
                            if (
                                last_item.get('kind') == 'message'
                                and last_item.get('role') == 'assistant'
                                and not last_item.get('phase')
                                and not last_item.get('tool_steps')
                                and (last_item.get('text') or last_item.get('raw_images'))
                            ):
                                last_item['phase'] = 'final_answer'
                    entry['turn_first_call_usage'] = None
                continue
            if kind != 'response_item':
                continue
            delegation = delegated_prompt(payload)
            if delegation is not None:
                request_id = extract_leading_request_id(delegation)
                entry['turn_source'] = 'app'
                entry['items'].append({
                    'kind': 'delegation',
                    'text': delegation,
                    'timestamp': record.get('timestamp'),
                    '_path': path,
                    **({'request_id': request_id} if request_id else {}),
                })
                continue
            if payload.get('type') in {'function_call', 'custom_tool_call', 'web_search_call'}:
                step = _codex_tool_step(payload)
                if step is not None:
                    reply_source = (
                        'cli'
                        if entry.get('file_source') == 'cli' or entry.get('turn_source') == 'cli'
                        else 'app'
                    )
                    prev = entry['items'][-1] if entry['items'] else None
                    if (
                        prev is not None
                        and prev.get('kind') == 'message'
                        and prev.get('role') == 'assistant'
                        and prev.get('phase') != 'final_answer'
                        and prev.get('reply_source') == reply_source
                    ):
                        _merge_tool_step(prev.setdefault('tool_steps', []), step)
                        entry['turn_last_asst_idx'] = len(entry['items']) - 1
                    else:
                        tool_msg = {
                            'kind': 'message',
                            'role': 'assistant',
                            'phase': 'commentary',
                            'text': '',
                            'timestamp': record.get('timestamp'),
                            'raw_images': [],
                            'reply_source': reply_source,
                            'tool_steps': [step],
                            '_path': path,
                        }
                        if entry.get('turn_usage') is not None or entry.get('turn_started_at') is not None:
                            cm = {}
                            if entry.get('turn_started_at') is not None:
                                cm['started_at'] = entry['turn_started_at']
                            if isinstance(entry.get('turn_usage'), dict):
                                cm['usage'] = dict(entry['turn_usage'])
                            if cm:
                                tool_msg['_codex_turn_metrics'] = cm
                        entry['items'].append(tool_msg)
                        entry['turn_last_asst_idx'] = len(entry['items']) - 1
                continue
            if payload.get('type') != 'message':
                continue
            role = payload.get('role')
            if role not in {'user', 'assistant'}:
                continue
            content = message_text(payload)
            request_id = None
            raw_images = []
            if role == 'user':
                raw_texts = []
                for (part_index, part) in enumerate(payload.get('content', [])):
                    if not isinstance(part, dict):
                        continue
                    if part.get('type') == 'input_text' and isinstance(part.get('text'), str):
                        raw_texts.append(part['text'])
                    elif part.get('type') == 'input_image':
                        image_url = part.get('image_url')
                        if not isinstance(image_url, str) or not re.match('^data:image/(?:png|jpeg|webp|gif);base64,', image_url):
                            continue
                        raw_images.append((path, current_offset, len(raw), part_index))
                if any(marker in raw_text for raw_text in raw_texts for marker in _CODEX_CLI_USER_MARKERS):
                    entry['turn_source'] = 'cli'
                elif content or raw_images:
                    entry['turn_source'] = entry.get('file_source') or 'app'
                request_id = next((rid for text in raw_texts
                                   if (rid := extract_leading_request_id(text))), None)
                request_id = request_id or extract_leading_request_id(content)
            if content or raw_images:
                raw_phase = payload.get('phase') if role == 'assistant' else None
                item_dict = {
                    'kind': 'message',
                    'role': role,
                    'phase': raw_phase.strip() if isinstance(raw_phase, str) and raw_phase.strip() else None,
                    'text': content,
                    'timestamp': record.get('timestamp'),
                    'raw_images': raw_images,
                    '_path': path,
                    **({'request_id': request_id} if request_id else {}),
                }
                if role == 'assistant':
                    item_dict['reply_source'] = (
                        'cli'
                        if entry.get('file_source') == 'cli' or entry.get('turn_source') == 'cli'
                        else 'app'
                    )
                    cm = {}
                    if entry.get('turn_started_at') is not None:
                        cm['started_at'] = entry['turn_started_at']
                    if isinstance(entry.get('turn_usage'), dict):
                        cm['usage'] = dict(entry['turn_usage'])
                    if entry.get('turn_duration_ms') is not None:
                        cm['duration_ms'] = entry['turn_duration_ms']
                    if cm:
                        item_dict['_codex_turn_metrics'] = cm
                entry['items'].append(item_dict)
                if role == 'assistant':
                    entry['turn_last_asst_idx'] = len(entry['items']) - 1
    except OSError:
        entry['retry_read'] = True
    else:
        entry.pop('retry_read', None)
    entry['file_stamp'] = stamp
    if entry['offset'] != initial_offset:
        entry['gen'] += 1
    file_caches.touch(cache_key, entry)
    return entry


def _read_codex_file_items(board, cache_key, path):
    """Incrementally parse raw Codex rollout items from a single JSONL file."""
    entry = _sync_codex_file_entry(board, cache_key, path)
    if entry is None:
        return []
    return _copy_codex_items(entry)


_ROLLOUT_INDEX_LOCK = threading.Lock()
_ROLLOUT_INDEX = {}  # str(sessions_dir) -> {'dir_mtimes': dict, 'by_dir': dict, 'by_id': dict, 'checked_at': float}
_ROLLOUT_INDEX_RECHECK_SECONDS = 0.5


def _scan_single_rollout_dir(dir_path):
    """Return `(subdirs, files)` from one directory via `os.scandir`."""
    subdirs = []
    files = {}
    try:
        with os.scandir(dir_path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append(entry.path)
                    elif entry.name.endswith('.jsonl') and entry.is_file(follow_symlinks=False):
                        files[entry.name] = Path(entry.path)
                except OSError:
                    continue
    except OSError:
        return [], {}
    return subdirs, files


def _refresh_rollout_index(sessions_dir, *, force=False):
    """Incrementally maintain a directory-mtime-indexed rollout map under `sessions_dir`."""
    root_str = str(sessions_dir)
    now = time.monotonic()
    with _ROLLOUT_INDEX_LOCK:
        state = _ROLLOUT_INDEX.get(root_str)
        if state is not None and not force and (now - state['checked_at']) < _ROLLOUT_INDEX_RECHECK_SECONDS:
            return state
        dir_mtimes = dict(state['dir_mtimes']) if state else {}
        by_dir = {k: dict(v) for k, v in state['by_dir'].items()} if state else {}
        by_id = dict(state['by_id']) if state else {}

    try:
        root_mtime = os.stat(root_str).st_mtime_ns
    except OSError:
        empty = {'dir_mtimes': {}, 'by_dir': {}, 'by_id': {}, 'checked_at': now}
        with _ROLLOUT_INDEX_LOCK:
            _ROLLOUT_INDEX[root_str] = empty
        return empty

    if not dir_mtimes:
        # Initial full build via fast os.scandir DFS.
        stack = [root_str]
        while stack:
            cur = stack.pop()
            try:
                cur_mtime = os.stat(cur).st_mtime_ns
            except OSError:
                continue
            dir_mtimes[cur] = cur_mtime
            subdirs, files = _scan_single_rollout_dir(cur)
            by_dir[cur] = files
            for fname, fpath in files.items():
                match = SESSION_ID_RE.search(fname)
                if match:
                    by_id[match.group(1)] = fpath
            stack.extend(subdirs)
    else:
        # Check known directories for mtime changes; only rescan mutated or newly added subdirs.
        to_scan = []
        removed = []
        for dpath, prev_mtime in list(dir_mtimes.items()):
            try:
                cur_mtime = os.stat(dpath).st_mtime_ns
            except OSError:
                removed.append(dpath)
                continue
            if cur_mtime != prev_mtime:
                to_scan.append((dpath, cur_mtime))
        if root_str not in dir_mtimes:
            to_scan.append((root_str, root_mtime))
        if removed or to_scan:
            for dpath in removed:
                dir_mtimes.pop(dpath, None)
                old_files = by_dir.pop(dpath, None) or {}
                for fname in old_files:
                    match = SESSION_ID_RE.search(fname)
                    if match and by_id.get(match.group(1)) == old_files[fname]:
                        by_id.pop(match.group(1), None)
            visited = set()
            while to_scan:
                cur, cur_mtime = to_scan.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                dir_mtimes[cur] = cur_mtime
                old_files = by_dir.get(cur) or {}
                subdirs, files = _scan_single_rollout_dir(cur)
                by_dir[cur] = files
                for fname, old_path in old_files.items():
                    if fname not in files:
                        match = SESSION_ID_RE.search(fname)
                        if match and by_id.get(match.group(1)) == old_path:
                            by_id.pop(match.group(1), None)
                for fname, fpath in files.items():
                    match = SESSION_ID_RE.search(fname)
                    if match:
                        by_id[match.group(1)] = fpath
                for sub in subdirs:
                    if sub not in dir_mtimes:
                        try:
                            to_scan.append((sub, os.stat(sub).st_mtime_ns))
                        except OSError:
                            continue

    new_state = {'dir_mtimes': dir_mtimes, 'by_dir': by_dir, 'by_id': by_id, 'checked_at': now}
    with _ROLLOUT_INDEX_LOCK:
        _ROLLOUT_INDEX[root_str] = new_state
        if len(_ROLLOUT_INDEX) > 16:
            oldest = min(_ROLLOUT_INDEX, key=lambda k: _ROLLOUT_INDEX[k]['checked_at'])
            if oldest != root_str:
                _ROLLOUT_INDEX.pop(oldest, None)
    return new_state


def _lookup_indexed_rollout(state, thread_id):
    hit = state['by_id'].get(thread_id)
    if hit is not None:
        return hit
    suffix = f'{thread_id}.jsonl'
    if not SESSION_ID_RE.fullmatch(str(thread_id or '')):
        for files in state['by_dir'].values():
            for fname, fpath in files.items():
                if fname.endswith(suffix):
                    return fpath
    return None


def _find_codex_rollout(board, thread_id):
    with board.lock:
        path = board.rollout_paths.get(thread_id)
    if path is None and thread_id:
        sessions_dir = paths.SESSIONS_DIR
        state = _refresh_rollout_index(sessions_dir, force=False)
        path = _lookup_indexed_rollout(state, thread_id)
        if path is None:
            # Force a cheap dir-mtime check if the cached snapshot is older than 0s
            # so newly created files (e.g. in fast tests) are never missed.
            state = _refresh_rollout_index(sessions_dir, force=True)
            path = _lookup_indexed_rollout(state, thread_id)
        if path is not None:
            with board.lock:
                board.rollout_paths[thread_id] = path
    return path


def _item_epoch(item):
    raw = (item or {}).get('timestamp')
    if isinstance(raw, (int, float)):
        return float(raw) / 1000.0 if raw > 1e11 else float(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            text = raw.strip()
            if text.endswith('Z'):
                text = text[:-1] + '+00:00'
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return None
    return None


def _fork_splice_start(child_items, seg):
    """Where a forked Codex CLI child's own turns begin inside its rollout.

    `fork_msg_count` counts the parent's items at fork time, which is right only when
    `thread/fork` copies the full history into the child rollout. Newer Codex builds
    write delta-only forked rollouts (`excludeTurns: true` / `forked_from_ordinal_exclusive`)
    containing only the child's own turns, so `fork_msg_count` lies past `len(child_items)`
    and would hide every reply in the child. Copied items preserve their original timestamps,
    while the child's own turns are written at or after `seg['created_at']`.
    """
    start = max(0, int(seg.get('fork_msg_count') or 0))
    created = seg.get('created_at')
    if seg.get('mode') != 'fork' or not isinstance(created, (int, float)):
        return start
    if start <= len(child_items):
        before = _item_epoch(child_items[start - 1]) if start else None
        if before is None or before < created - 2:
            return start
    for index, item in enumerate(child_items):
        stamp = _item_epoch(item)
        if stamp is not None and stamp >= created - 2:
            return index
    return len(child_items)


def _resolve_codex_phases(messages, open_turn=False):
    """Infer commentary vs final_answer for Codex assistant messages lacking explicit phase.

    Models that emit explicit phase (commentary / final_answer) keep their declared phase.
    Models that omit phase (e.g. non-GPT models via Aiden gateway) keep tool-bearing or
    intermediate replies in commentary, while promoting the final text/image reply before the
    next user prompt (or at transcript end once the turn completes) to final_answer.
    """
    for idx, msg in enumerate(messages):
        if msg.get('role') != 'assistant':
            continue
        if msg.get('phase'):
            continue
        has_body = bool((msg.get('text') or '').strip() or msg.get('images') or msg.get('inline_images'))
        if not has_body or msg.get('tool_steps'):
            msg['phase'] = 'commentary'
            continue
        next_role = None
        for rest in messages[idx + 1:]:
            rest_role = rest.get('role')
            if rest_role in {'user', 'assistant'}:
                next_role = rest_role
                break
        if next_role == 'assistant':
            msg['phase'] = 'commentary'
        elif next_role == 'user':
            msg['phase'] = 'final_answer'
        else:
            msg['phase'] = 'commentary' if open_turn else 'final_answer'


def _read_codex_transcript(board, session_id):
    with _session_transcript_lock(board, session_id):
        with board.lock:
            task = dict((getattr(board, 'sessions', None) or {}).get(session_id) or {})
        root_path = _find_codex_rollout(board, session_id)
        cont = cli_continuations.get(session_id)
        chain = (cont or {}).get('cli_chain') or []
        if root_path is None and not chain:
            return {'messages': [], 'revision': 0}
        root_entry = _sync_codex_file_entry(board, (session_id, None), root_path) if root_path else None
        if root_entry and (root_entry.get('originator') is not None or root_entry.get('source') is not None):
            with board.lock:
                live_task = (getattr(board, 'sessions', None) or {}).get(session_id)
                if live_task is not None:
                    apply_session_origin(live_task, originator=root_entry.get('originator'), source=root_entry.get('source'))
        resolved_segs = []
        seg_sigs = []
        for seg in chain:
            cli_id = seg.get('cli_id')
            if not cli_id:
                continue
            child_path = _find_codex_rollout(board, cli_id)
            if child_path is None:
                continue
            child_entry = _sync_codex_file_entry(board, (session_id, cli_id), child_path)
            start = _fork_splice_start(child_entry['items'], seg)
            end = seg.get('child_end_msg')
            anchor = int(seg.get('app_anchor_count') or 0)
            seg_sigs.append((
                str(child_path),
                cli_id,
                child_entry['offset'],
                len(child_entry['items']),
                child_entry.get('file_stamp'),
                child_entry.get('gen', 0),
                start,
                end,
                anchor,
            ))
            resolved_segs.append((seg, child_entry, start, end))
        entries_for_ctx = [seg[1] for seg in reversed(resolved_segs)] + ([root_entry] if root_entry else [])
        ctx_entry = next((e for e in entries_for_ctx if e and (e.get('context_tokens') or 0) > 0), None)
        comp_counts = [int(e.get('compaction_count') or 0) for e in entries_for_ctx if e]
        comp_times = [e.get('last_compaction_at') for e in entries_for_ctx if e and e.get('last_compaction_at') is not None]
        max_compactions = max(comp_counts, default=0)
        latest_comp_at = max(comp_times, default=None)
        if ctx_entry is not None or max_compactions > 0:
            with board.lock:
                live_task = (getattr(board, 'sessions', None) or {}).get(session_id)
                if live_task is not None:
                    if max_compactions > 0 and not live_task.get('compaction_count'):
                        live_task['compaction_count'] = max_compactions
                        if latest_comp_at is not None:
                            live_task['last_compaction_at'] = latest_comp_at
                    if ctx_entry is not None and not live_task.get('context_tokens'):
                        live_task['context_tokens'] = ctx_entry['context_tokens']
                        if ctx_entry.get('context_limit'):
                            live_task['context_limit'] = ctx_entry['context_limit']
                        live_task.setdefault('compaction_count', max_compactions)
        root_sig = (
            str(root_path) if root_path else '',
            root_entry['offset'] if root_entry else 0,
            len(root_entry['items']) if root_entry else 0,
            root_entry.get('file_stamp') if root_entry else None,
            root_entry.get('gen', 0) if root_entry else 0,
        )
        open_turn = bool(task.get('status') == 'running')
        cache_key = (
            'codex',
            root_sig,
            tuple(seg_sigs),
            str(task.get('cwd') or ''),
            str(paths.DATA_DIR),
            str(Path.home()),
            bool(task.get('created_by_board')),
            open_turn,
            transcript_metrics_version(task) if not open_turn else None,
        )
        cached = get_formatted_transcript(board, session_id, cache_key)
        if cached is not None:
            res = {'messages': list(cached['formatted']), 'revision': cached['revision']}
            if cached.get('current_turn_metrics'):
                res['current_turn_metrics'] = dict(cached['current_turn_metrics'])
            return res

        root_items = _copy_codex_items(root_entry) if root_entry else []
        segment_pairs = []
        for seg, child_entry, start, end in resolved_segs:
            child_items = _copy_codex_items(child_entry)
            sliced = child_items[start:end] if isinstance(end, int) else child_items[start:]
            segment_pairs.append((seg, sliced))
        merged_items = cli_continuations.splice_segments(root_items, segment_pairs)
        formatted = []
        images_map = {}
        for item in merged_items:
            message_index = len(formatted)
            if item.get('kind') == 'delegation':
                content = item['text']
                if item.get('request_id'):
                    content = content.replace(f"<session-board-request>{item['request_id']}</session-board-request>", '', 1).lstrip()
                refs = extract_referenced_sessions(content)
                (delegation, quote, stage, board_images) = presented_prompt(content)
                if not delegation and not board_images:
                    continue
                formatted.append({
                    'role': 'user',
                    'phase': None,
                    'text': delegation,
                    'timestamp': item.get('timestamp'),
                    'images': board_images,
                    'quote': quote,
                    'confirmation_stage': stage,
                    'from_board': True,
                    'via_cli': bool(item.get('via_cli')),
                    **({'request_id': item['request_id']} if item.get('request_id') else {}),
                    **({'referenced_sessions': refs} if refs else {}),
                })
                continue
            role = item['role']
            content = item['text']
            images = []
            for (img_path, offset, length, part_index) in item.get('raw_images') or []:
                image_index = len(images)
                images_map[message_index, image_index] = ('codex', img_path, offset, length, part_index)
                images.append({'url': f'/api/sessions/{session_id}/images/{message_index}/{image_index}', 'alt': f'图片 {image_index + 1}'})
            (quote, stage) = (None, None)
            refs = []
            if role == 'user':
                if item.get('request_id'):
                    content = content.replace(f"<session-board-request>{item['request_id']}</session-board-request>", '', 1).lstrip()
                refs = extract_referenced_sessions(content)
                (content, quote, stage, board_images) = presented_prompt(content)
                images.extend(board_images)
            tool_steps = [dict(step) for step in (item.get('tool_steps') or ())]
            if not content and not images and not tool_steps:
                continue
            (inline_images, locations) = capture_images(content, session_id, item.get('timestamp'), message_index, len(images), paths.DATA_DIR, cwd=task.get('cwd'))
            images_map.update(locations)
            msg = {
                'role': role,
                'phase': item.get('phase') if role == 'assistant' else None,
                'text': content,
                'timestamp': item.get('timestamp'),
                'images': images,
                'inline_images': inline_images,
                'quote': quote,
                'confirmation_stage': stage,
                'from_board': bool(item.get('from_board')),
                'via_cli': bool(item.get('via_cli')),
            }
            if tool_steps:
                msg['tool_steps'] = tool_steps
            if item.get('request_id'):
                msg['request_id'] = item['request_id']
            if refs:
                msg['referenced_sessions'] = refs
            if isinstance(item.get('_codex_turn_metrics'), dict):
                msg['_codex_turn_metrics'] = dict(item['_codex_turn_metrics'])
            if role == 'assistant':
                entry_file_source = item.get('_file_source')
                reply_source = item.get('reply_source') or ('cli' if entry_file_source == 'cli' else 'app')
                if item.get('via_cli') or (task.get('created_by_board') and entry_file_source != 'app'):
                    reply_source = 'cli'
                msg['reply_source'] = reply_source
            formatted.append(msg)
        _resolve_codex_phases(formatted, open_turn=open_turn)
        cur_metrics, mrev = attach_turn_metrics(
            formatted,
            open_turn=open_turn,
            fallback_turn_started_at=task.get('turn_started_at') or task.get('prompt_at'),
            fallback_last_duration_ms=task.get('last_turn_duration_ms'),
            fallback_last_tokens=task.get('current_turn_tokens') if open_turn else task.get('last_turn_tokens'),
            fallback_last_usage=task.get('current_turn_usage') if open_turn else task.get('last_turn_usage'),
        )
        publish_transcript_images(board, session_id, root_path, formatted, images_map)
        tool_total = sum(int(step.get('count') or 1) for m in formatted for step in (m.get('tool_steps') or ()))
        finals = sum(1 for m in formatted if m.get('phase') == 'final_answer')
        revision = len(formatted) + tool_total + finals + mrev
        put_formatted_transcript(board, session_id, cache_key, {
            'formatted': formatted,
            'images_map': images_map,
            'revision': revision,
            'current_turn_metrics': cur_metrics,
        })
        res = {'messages': list(formatted), 'revision': revision}
        if cur_metrics:
            res['current_turn_metrics'] = dict(cur_metrics)
        return res
