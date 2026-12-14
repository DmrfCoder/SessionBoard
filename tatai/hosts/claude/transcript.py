"""Claude transcripts: the root session spliced with the board's CLI continuations."""
from datetime import datetime
import json
from pathlib import Path

import claude_sessions
import cli_continuations
from inline_images import capture_images
import session_hosts

from tatai import paths
from tatai.core.prompts import (
    BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, SESSION_REFS_START, extract_referenced_sessions,
    presented_prompt, strip_prompt_prefixes,
)
from tatai.core.transcript_cache import (
    _session_transcript_lock,
    _transcript_lock,
    get_formatted_transcript,
    publish_transcript_images,
    put_formatted_transcript,
    transcript_file_cache,
    transcript_file_replaced,
    transcript_file_stamp,
    transcript_metrics_version,
    transcript_revision,
)
from tatai.core.turn_metrics import attach_turn_metrics
from tatai.hosts.origins import apply_session_origin

_MAX_TOOL_SUMMARY = 160
_MAX_TOOL_STEPS = 30
_TOOL_KIND_MAP = {
    'command': {'bash', 'exec_command', 'shell', 'shell_command', 'run_command', 'terminal'},
    'read': {'read', 'read_file', 'view_file', 'ls', 'list_dir', 'notebookread', 'read_resource', 'list_resources'},
    'edit': {'edit', 'multiedit', 'write', 'notebookedit', 'apply_patch', 'edit_file', 'write_file'},
    'search': {'grep', 'glob', 'grep_search', 'find_files', 'search_files'},
    'web': {'websearch', 'webfetch', 'web_search', 'search_web', 'fetch_url'},
    'agent': {'agent', 'task', 'invoke_subagent', 'subagent', 'send_message', 'swarm'},
    'question': {'askuserquestion', 'ask_question', 'request_user_input'},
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


def _claude_tool_kind(name):
    low = (name or '').strip().lower()
    for kind, names in _TOOL_KIND_MAP.items():
        if low in names:
            return kind
    return 'tool'


def _summarize_claude_tool_input(name, raw_input):
    if not isinstance(raw_input, dict):
        return _clean_one_line(raw_input) if isinstance(raw_input, str) else ''
    low = name.lower()
    if low == 'askuserquestion':
        questions = raw_input.get('questions')
        if isinstance(questions, list) and questions:
            first = questions[0].get('question') if isinstance(questions[0], dict) else ''
            if isinstance(first, str) and first.strip():
                suffix = f'（共 {len(questions)} 题）' if len(questions) > 1 else ''
                return _clean_one_line(first.strip()[:120] + suffix)
    if low == 'bash':
        for key in ('command', 'description'):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return _clean_one_line(val)
    if low in {'grep', 'glob'}:
        pattern = raw_input.get('pattern')
        target = raw_input.get('path')
        if isinstance(pattern, str) and pattern.strip():
            base = _clean_one_line(pattern, 110)
            if isinstance(target, str) and target.strip():
                return _clean_one_line(f'{base} ({_short_path(target)})')
            return base
    for key in ('file_path', 'notebook_path', 'path', 'target_file'):
        val = raw_input.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_one_line(_short_path(val))
    for key in ('command', 'cmd', 'pattern', 'query', 'url', 'description', 'subagent_type', 'prompt', 'message', 'title', 'name', 'action'):
        val = raw_input.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_one_line(val)
    for val in raw_input.values():
        if isinstance(val, str) and val.strip():
            return _clean_one_line(val)
    return ''


def _merge_tool_steps(target, new_steps):
    for step in new_steps:
        key = (step['name'], step['kind'], step['summary'])
        matched = False
        for existing in target:
            if (existing['name'], existing['kind'], existing['summary']) == key:
                existing['count'] = int(existing.get('count') or 1) + int(step.get('count') or 1)
                matched = True
                break
        if not matched and len(target) < _MAX_TOOL_STEPS:
            target.append(dict(step))


def _extract_claude_tool_steps(parts):
    if not isinstance(parts, list):
        return []
    steps = []
    for part in parts:
        if not isinstance(part, dict) or part.get('type') != 'tool_use':
            continue
        name = part.get('name')
        if not isinstance(name, str) or not name.strip() or name == claude_sessions.WRAP_UP_TOOL:
            continue
        clean_name = name.strip()[:64]
        step = {
            'name': clean_name,
            'kind': _claude_tool_kind(clean_name),
            'summary': _summarize_claude_tool_input(clean_name, part.get('input')),
            'count': 1,
        }
        _merge_tool_steps(steps, [step])
    return steps


def _sync_claude_file_entry(board, cache_key, path):
    """Incrementally parse raw Claude message items (including tool_use steps) into the file cache entry."""
    if path is None:
        return None
    file_caches = transcript_file_cache(board, '_claude_file_caches')
    with _transcript_lock(board):
        entry = file_caches.get(cache_key)
    if entry is None or entry['path'] != path:
        entry = {'path': path, 'offset': 0, 'items': [], 'last_entrypoint': None, 'can_attach_ask': False, 'gen': 1, 'first_entrypoint': None}
        with _transcript_lock(board):
            file_caches[cache_key] = entry
    try:
        stamp = transcript_file_stamp(path)
        if transcript_file_replaced(entry.get('file_stamp'), stamp, entry['offset']):
            entry.update(offset=0, items=[], last_entrypoint=None, can_attach_ask=False, first_entrypoint=None)
            entry['gen'] = entry.get('gen', 0) + 1
    except OSError:
        return entry
    entry['file_stamp'] = stamp
    prev_offset = entry['offset']
    prev_entrypoint = entry.get('last_entrypoint')
    new_items, new_offset = claude_sessions.read_messages(
        path, prev_offset, last_entrypoint=prev_entrypoint, state=entry
    )
    entry['offset'] = new_offset
    if new_offset > prev_offset:
        entry['gen'] = entry.get('gen', 0) + 1
        try:
            with path.open('rb') as stream:
                stream.seek(prev_offset)
                raw_slice = stream.read(new_offset - prev_offset)
            items_by_start = {
                item['line'][0]: item
                for item in new_items
                if isinstance(item.get('line'), tuple)
            }
            consumed = set()
            position = prev_offset
            current_ep = prev_entrypoint
            for raw in raw_slice.splitlines(keepends=True):
                line_start = position
                position += len(raw)
                record = None
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    record = None
                if isinstance(record, dict) and not record.get('isSidechain'):
                    raw_ep = record.get('entrypoint')
                    if isinstance(raw_ep, str) and raw_ep.strip():
                        current_ep = raw_ep.strip()
                item = items_by_start.get(line_start)
                if item is not None:
                    consumed.add(line_start)
                    if item.get('role') == 'assistant' and isinstance(record, dict):
                        parts = (record.get('message') or {}).get('content')
                        steps = _extract_claude_tool_steps(parts)
                        if steps:
                            _merge_tool_steps(item.setdefault('tool_steps', []), steps)
                    entry['items'].append(item)
                    continue
                if not isinstance(record, dict) or record.get('isSidechain') or record.get('type') != 'assistant':
                    continue
                message = record.get('message')
                if not isinstance(message, dict):
                    continue
                rec_usage = claude_sessions._extract_claude_usage(message.get('usage'))
                rec_mid = message.get('id')
                steps = _extract_claude_tool_steps(message.get('content'))
                if not steps:
                    if rec_usage is not None and rec_mid and entry['items']:
                        prev_a = entry['items'][-1]
                        if prev_a.get('role') == 'assistant':
                            prev_a.setdefault('_turn_usages', {})[rec_mid] = rec_usage
                    continue
                ep = record.get('entrypoint')
                ep = ep.strip() if isinstance(ep, str) and ep.strip() else current_ep
                prev = entry['items'][-1] if entry['items'] else None
                same_ep = (not ep or not prev.get('entrypoint') or prev.get('entrypoint') == ep) if prev else False
                if (
                    prev is not None
                    and prev.get('role') == 'assistant'
                    and not (prev.get('next_step') and not prev.get('text'))
                    and same_ep
                ):
                    _merge_tool_steps(prev.setdefault('tool_steps', []), steps)
                    if rec_usage is not None:
                        if rec_mid:
                            prev.setdefault('_turn_usages', {})[rec_mid] = rec_usage
                        elif '_usage' not in prev:
                            prev['_usage'] = rec_usage
                else:
                    tool_item = {
                        'role': 'assistant',
                        'text': '',
                        'timestamp': record.get('timestamp'),
                        'images': [],
                        'board': False,
                        'message_id': rec_mid,
                        'next_step': None,
                        'line': (line_start, len(raw)),
                        'tool_steps': steps,
                        'tool_only': True,
                    }
                    if rec_usage is not None:
                        tool_item['_usage'] = rec_usage
                        if rec_mid:
                            tool_item['_usage_key'] = rec_mid
                    if claude_sessions._calls_ask_question(message.get('content')):
                        tool_item['asks_question'] = True
                    if ep:
                        tool_item['entrypoint'] = ep
                    entry['items'].append(tool_item)
            for item in new_items:
                line_info = item.get('line')
                if not isinstance(line_info, tuple) or line_info[0] not in consumed:
                    entry['items'].append(item)
        except OSError:
            entry['items'].extend(new_items)
    elif new_items:
        entry['gen'] = entry.get('gen', 0) + 1
        entry['items'].extend(new_items)
    if entry.get('first_entrypoint') is None:
        entry['first_entrypoint'] = next((item.get('entrypoint') for item in entry['items'] if item.get('entrypoint')), None)
    return entry


def _read_claude_file_items(board, cache_key, path):
    """Incrementally parse raw Claude message items (including tool_use steps) from a single JSONL file."""
    entry = _sync_claude_file_entry(board, cache_key, path)
    if entry is None:
        return []
    return _copy_claude_items(entry['items'], path)


def _copy_claude_items(items, path):
    out = []
    for item in items:
        copied = dict(item, _path=path)
        if item.get('tool_steps'):
            copied['tool_steps'] = [dict(step) for step in item['tool_steps']]
        if isinstance(item.get('_turn_usages'), dict):
            copied['_turn_usages'] = {k: dict(v) for k, v in item['_turn_usages'].items()}
        if isinstance(item.get('_usage'), dict):
            copied['_usage'] = dict(item['_usage'])
        out.append(copied)
    return out


def _compute_claude_phased(formatted, open_turn, task=None):
    messages = claude_sessions.with_phases(formatted, open_turn)
    for m in messages:
        tool_only = bool(m.pop('tool_only', False))
        if tool_only and not m.get('text'):
            m['phase'] = 'commentary'
    task = task or {}
    cur_metrics, mrev = attach_turn_metrics(
        messages,
        open_turn=open_turn,
        fallback_turn_started_at=task.get('turn_started_at') or task.get('prompt_at'),
        fallback_last_duration_ms=task.get('last_turn_duration_ms'),
        fallback_last_tokens=task.get('current_turn_tokens') if open_turn else task.get('last_turn_tokens'),
        fallback_last_usage=task.get('current_turn_usage') if open_turn else task.get('last_turn_usage'),
    )
    tool_total = sum(int(step.get('count') or 1) for m in messages for step in (m.get('tool_steps') or ()))
    return messages, transcript_revision(messages, open_turn) + tool_total * 2 + mrev, cur_metrics


def _item_epoch(item):
    value = item.get('timestamp') if isinstance(item, dict) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _fork_splice_start(child_items, seg):
    """Where a forked board CLI child's own turns begin inside its transcript.

    `fork_msg_count` counts the root's items at fork time, which is right only when the
    fork copies the whole history. After a compaction Claude forks just the tail since the
    last compact boundary, so that count can lie past the child's end and hide every new
    turn. The copied items keep their original timestamps, so the child's own turns are
    the ones written at or after the fork.
    """
    start = max(0, int(seg.get('fork_msg_count') or 0))
    created = seg.get('created_at')
    if seg.get('mode') != 'fork' or not isinstance(created, (int, float)):
        return start
    if start <= len(child_items):
        before = _item_epoch(child_items[start - 1]) if start else None
        if before is None or before < created - 2:
            return start  # the count lands right after the copied history: trust it
    for index, item in enumerate(child_items):
        stamp = _item_epoch(item)
        if stamp is not None and stamp >= created - 2:
            return index
    return len(child_items)


def read_claude_transcript(board, session_id):
    """Read and splice the root Claude transcript with any forked board CLI continuations."""
    with _session_transcript_lock(board, session_id):
        with board.lock:
            task = dict(board.sessions.get(session_id) or {})
            hints = dict(getattr(board, 'claude_transcripts', {}))
        native = task.get('native_session_id')
        open_turn = bool(task.get('status') == 'running')
        root_path = claude_sessions.find_transcript(native, hints.get(session_id)) if native else None
        cont = cli_continuations.get(session_id)
        chain = (cont or {}).get('cli_chain') or []
        if root_path is None and not chain:
            return {'messages': [], 'revision': 0, 'source': 'claude_transcript'}
        root_entry = _sync_claude_file_entry(board, (session_id, None), root_path) if root_path else None
        first_ep = root_entry.get('first_entrypoint') if root_entry else None
        if first_ep:
            with board.lock:
                live_task = (getattr(board, 'sessions', None) or {}).get(session_id)
                if live_task is not None:
                    apply_session_origin(live_task, entrypoint=first_ep)
        resolved_segs = []
        seg_sigs = []
        for seg in chain:
            cli_id = seg.get('cli_id')
            if not cli_id:
                continue
            child_sid = seg.get('child_session_id') or session_hosts.canonical('claude', cli_id)
            child_path = claude_sessions.find_transcript(cli_id, hints.get(child_sid))
            if child_path is None:
                continue
            child_entry = _sync_claude_file_entry(board, (session_id, cli_id), child_path)
            start = _fork_splice_start(child_entry['items'], seg)
            end = seg.get('child_end_msg')
            anchor = int(seg.get('app_anchor_count') or 0)
            seg_sigs.append((
                str(child_path),
                child_sid,
                child_entry['offset'],
                len(child_entry['items']),
                child_entry.get('gen', 0),
                start,
                end,
                anchor,
            ))
            resolved_segs.append((seg, child_entry, child_path, start, end))
        root_sig = (
            str(root_path) if root_path else '',
            root_entry['offset'] if root_entry else 0,
            len(root_entry['items']) if root_entry else 0,
            root_entry.get('gen', 0) if root_entry else 0,
        )
        cache_key = (
            'claude',
            root_sig,
            tuple(seg_sigs),
            str(task.get('cwd') or ''),
            str(paths.DATA_DIR),
            str(Path.home()),
            bool(task.get('created_by_board')),
            str(task.get('desktop_local_id') or ''),
        )
        metrics_version = transcript_metrics_version(task) if not open_turn else None
        cached = get_formatted_transcript(board, session_id, cache_key)
        if cached is not None:
            publish_transcript_images(board, session_id, root_path, cached['formatted'], cached['images_map'])
            phased_version, phased = cached['phased_by_open'].get(open_turn, (None, None))
            if phased is None or phased_version != metrics_version:
                phased = _compute_claude_phased(cached['formatted'], open_turn, task=task)
                cached['phased_by_open'][open_turn] = (metrics_version, phased)
            messages, revision, cur_metrics = phased
            res = {'messages': list(messages), 'revision': revision, 'source': 'claude_transcript'}
            if cur_metrics:
                res['current_turn_metrics'] = dict(cur_metrics)
            return res

        root_items = _copy_claude_items(root_entry['items'], root_path) if root_entry else []
        segment_pairs = []
        for seg, child_entry, child_path, start, end in resolved_segs:
            child_items = _copy_claude_items(child_entry['items'], child_path)
            sliced = child_items[start:end] if isinstance(end, int) else child_items[start:]
            segment_pairs.append((seg, sliced))
        merged_items = cli_continuations.splice_segments(root_items, segment_pairs)
        formatted = []
        images_map = {}
        for item in merged_items:
            message_index = len(formatted)
            item_path = item.get('_path') or root_path
            images = []
            for (part_index, _media) in item['images']:
                image_index = len(images)
                images_map[message_index, image_index] = ('claude', item_path, item['line'], part_index)
                images.append({'url': f'/api/sessions/{session_id}/images/{message_index}/{image_index}', 'alt': f'图片 {image_index + 1}'})
            (text, quote, stage) = (cli_continuations.strip_handoff(item['text'] or ''), None, None)
            refs = extract_referenced_sessions(text) if item['role'] == 'user' else []
            if item['role'] == 'user' and (item.get('board') or item.get('via_cli') or item.get('from_board') or BOARD_IMAGES_MARKER in (text or '') or REPLY_LANGUAGE_NOTE in (text or '') or SESSION_REFS_START in (text or '') or '<待确认的用户需求>' in (text or '') or '引用消息（JSON 数据）：' in (text or '')):
                (text, quote, stage, board_images) = presented_prompt(text)
                images.extend(board_images)
            elif item['role'] == 'user':
                text = strip_prompt_prefixes(text)
            if item['role'] == 'user' and not text and not images:
                continue
            (inline_images, locations) = capture_images(text, session_id, item['timestamp'], message_index, len(images), paths.DATA_DIR, cwd=task.get('cwd'))
            images_map.update(locations)
            msg = {
                'role': item['role'],
                'text': text,
                'timestamp': item['timestamp'],
                'images': images,
                'inline_images': inline_images,
                'quote': quote,
                'confirmation_stage': stage,
                'from_board': bool(item.get('board') or item.get('from_board')),
                'via_cli': bool(item.get('via_cli')),
                'next_step': item.get('next_step'),
                'asks_question': bool(item.get('asks_question')),
            }
            if item.get('tool_steps'):
                msg['tool_steps'] = [dict(step) for step in item['tool_steps']]
            if refs:
                msg['referenced_sessions'] = refs
            if isinstance(item.get('_usage'), dict):
                msg['_usage'] = dict(item['_usage'])
                if item.get('_usage_key') is not None:
                    msg['_usage_key'] = item['_usage_key']
            if isinstance(item.get('_turn_usages'), dict):
                msg['_turn_usages'] = {k: dict(v) for k, v in item['_turn_usages'].items()}
            if item.get('tool_only'):
                msg['tool_only'] = True
            if item['role'] == 'assistant':
                entrypoint = item.get('entrypoint')
                if item.get('via_cli') or entrypoint in {'cli', 'sdk-cli'}:
                    reply_source = 'cli'
                elif entrypoint == 'claude-desktop':
                    reply_source = 'app'
                else:
                    reply_source = 'cli' if (task.get('created_by_board') and not task.get('desktop_local_id')) else 'app'
                msg['reply_source'] = reply_source
            if item.get('request_id'):
                msg['request_id'] = item['request_id']
            formatted.append(msg)
        publish_transcript_images(board, session_id, root_path, formatted, images_map)
        messages, revision, cur_metrics = _compute_claude_phased(formatted, open_turn, task=task)
        put_formatted_transcript(board, session_id, cache_key, {
            'formatted': formatted,
            'images_map': images_map,
            'phased_by_open': {open_turn: (metrics_version, (messages, revision, cur_metrics))},
        })
        res = {
            'messages': list(messages),
            'revision': revision,
            'source': 'claude_transcript',
        }
        if cur_metrics:
            res['current_turn_metrics'] = dict(cur_metrics)
        return res
