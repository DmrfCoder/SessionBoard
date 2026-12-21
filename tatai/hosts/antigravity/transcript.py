"""Antigravity transcripts: the root conversation spliced with the board's CLI continuations."""
import json
from pathlib import Path

import antigravity_sessions
import cli_continuations
from inline_images import capture_images
import session_hosts

from tatai import paths
from tatai.core.goal_anchor import strip_goal_snapshots
from tatai.core.prompts import (
    BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, REPLY_STYLE_START, SESSION_REFS_START,
    VISUAL_GUIDANCE_START, extract_referenced_sessions,
    presented_prompt, strip_prompt_prefixes,
)
from tatai.core.transcript_cache import (
    _session_transcript_lock,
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

_MAX_TOOL_SUMMARY = 160
_MAX_TOOL_STEPS = 30
_TOOL_KIND_MAP = {
    'command': {'bash', 'exec_command', 'shell', 'shell_command', 'run_command', 'command_status', 'send_command_input', 'write_stdin', 'terminal'},
    'read': {'read', 'read_file', 'view_file', 'view_file_outline', 'view_code_item', 'list_dir', 'ls', 'read_terminal', 'read_resource', 'list_resources'},
    'edit': {'edit', 'edit_file', 'write', 'write_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content', 'apply_patch'},
    'search': {'grep', 'glob', 'grep_search', 'find_by_name', 'find_files'},
    'web': {'search_web', 'web_search', 'read_url_content', 'open_browser_url', 'browser_subagent', 'fetch_url'},
    'agent': {'invoke_subagent', 'send_message', 'manage_task', 'manage_subagents', 'swarm', 'schedule', 'agent', 'task'},
    'question': {'ask_question', 'askuserquestion', 'request_user_input'},
}


def _clean_one_line(value, limit=_MAX_TOOL_SUMMARY):
    if not isinstance(value, str):
        return ''
    first = next((line.strip() for line in value.splitlines() if line.strip()), '')
    compact = ' '.join(first.split())
    if len(compact) <= limit:
        return compact
    return compact[:limit - 1].rstrip() + '…'


def _antigravity_tool_kind(name):
    low = (name or '').strip().lower()
    for kind, names in _TOOL_KIND_MAP.items():
        if low in names:
            return kind
    return 'tool'


def _summarize_antigravity_tool_args(name, args):
    if not isinstance(args, dict):
        return ''
    decode = antigravity_sessions._decode_arg
    detail = ''
    if name == 'ask_question':
        questions = decode(args.get('questions'))
        if isinstance(questions, list) and questions:
            first = questions[0].get('question') if isinstance(questions[0], dict) else ''
            if isinstance(first, str) and first.strip():
                suffix = f'（共 {len(questions)} 题）' if len(questions) > 1 else ''
                detail = first.strip()[:120] + suffix
    elif name == 'invoke_subagent':
        sub_type = decode(args.get('TypeName'))
        role = decode(args.get('Role'))
        bits = [x.strip() for x in (sub_type, role) if isinstance(x, str) and x.strip()]
        detail = ' · '.join(bits)
    elif name == 'send_message':
        msg = decode(args.get('Message'))
        if isinstance(msg, str) and msg.strip():
            detail = msg.strip().splitlines()[0]
    elif name in {'manage_task', 'manage_subagents'}:
        action = decode(args.get('Action'))
        if isinstance(action, str) and action.strip():
            detail = action.strip()
    elif name == 'swarm':
        action = decode(args.get('action'))
        target = decode(args.get('name') or args.get('title'))
        bits = [x.strip() for x in (action, target) if isinstance(x, str) and x.strip()]
        detail = ' '.join(bits)
    elif name == 'schedule':
        prompt = decode(args.get('Prompt'))
        if isinstance(prompt, str) and prompt.strip():
            detail = prompt.strip().splitlines()[0]
    elif name == 'search_marketplace':
        queries = decode(args.get('queries'))
        if isinstance(queries, list):
            detail = ', '.join(str(q).strip() for q in queries[:3] if str(q).strip())
    if not detail:
        for key in ('toolSummary', 'Path', 'AbsolutePath', 'TargetFile', 'DirectoryPath', 'SearchPath', 'query', 'Url'):
            val = decode(args.get(key))
            if isinstance(val, str) and val.strip():
                detail = Path(val).name if key in {'Path', 'AbsolutePath', 'TargetFile'} and '/' in val else val.strip()
                break
    if not detail:
        cmd = decode(args.get('CommandLine') or args.get('command'))
        if isinstance(cmd, str) and cmd.strip():
            detail = cmd.strip().splitlines()[0]
    return _clean_one_line(detail)


def _extract_antigravity_tool_steps(tool_calls):
    if not isinstance(tool_calls, list) or not tool_calls:
        return []
    steps = []
    for call in tool_calls:
        if not isinstance(call, dict) or not isinstance(call.get('name'), str) or not call['name'].strip():
            continue
        name = call['name'].strip()[:64]
        args = call.get('args') if isinstance(call.get('args'), dict) else {}
        step = {
            'name': name,
            'kind': _antigravity_tool_kind(name),
            'summary': _summarize_antigravity_tool_args(name, args),
            'count': 1,
        }
        key = (step['name'], step['kind'], step['summary'])
        matched = False
        for existing in steps:
            if (existing['name'], existing['kind'], existing['summary']) == key:
                existing['count'] = int(existing.get('count') or 1) + 1
                matched = True
                break
        if not matched and len(steps) < _MAX_TOOL_STEPS:
            steps.append(step)
    return steps


def _copy_antigravity_items(items, path):
    out = []
    for item in items:
        copied = dict(item, _path=path)
        if item.get('tool_steps'):
            copied['tool_steps'] = [dict(step) for step in item['tool_steps']]
        out.append(copied)
    return out


def _sync_antigravity_file_entry(board, cache_key, path):
    """Incrementally parse raw Antigravity message items (with structured tool_steps) into the file cache entry."""
    if path is None:
        return None
    file_caches = transcript_file_cache(board, '_agy_file_caches')
    entry = file_caches.get(cache_key)
    if entry is None or entry['path'] != path:
        entry = {'path': path, 'offset': 0, 'items': [], 'pending_questions': None, 'gen': 1}
    try:
        stamp = transcript_file_stamp(path)
    except OSError:
        return entry
    if entry.get('file_stamp') == stamp and not entry.get('retry_read'):
        return entry
    file_caches.pop(cache_key, None)
    if transcript_file_replaced(entry.get('file_stamp'), stamp, entry['offset']):
        entry.update(
            offset=0, items=[], pending_questions=None,
            daemon_task_ids=set(), last_step_ts=0.0, last_reply_tool_less=False,
            pending_calls=[], generic_idx=0, in_scheduled_turn=False,
        )
        entry['gen'] = entry.get('gen', 0) + 1
    prev_offset = entry['offset']
    new_items, new_offset = antigravity_sessions.read_messages(
        path, prev_offset, state=entry, include_compactions=True,
    )
    entry['offset'] = new_offset
    if new_offset > prev_offset or new_items:
        entry['gen'] = entry.get('gen', 0) + 1
    if new_items:
        assistant_with_line = [
            item for item in new_items
            if item.get('role') == 'assistant' and isinstance(item.get('line'), tuple)
        ]
        if assistant_with_line:
            try:
                with Path(path).open('rb') as stream:
                    for item in assistant_with_line:
                        start, length = item['line']
                        if length <= 0 or length > 8 * 1024 * 1024:
                            continue
                        stream.seek(start)
                        try:
                            record = json.loads(stream.read(length))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if isinstance(record, dict) and record.get('type') == 'PLANNER_RESPONSE':
                            steps = _extract_antigravity_tool_steps(record.get('tool_calls'))
                            if steps:
                                item['tool_steps'] = steps
            except OSError:
                pass
    entry['items'].extend(new_items)
    # A failed read can return the original offset. Retry while bytes remain.
    entry['retry_read'] = new_offset == prev_offset and stamp[2] > prev_offset
    entry['file_stamp'] = stamp
    file_caches.touch(cache_key, entry)
    return entry


def _read_antigravity_file_items(board, cache_key, path):
    """Incrementally parse raw Antigravity message items (with structured tool_steps) from a single JSONL file."""
    entry = _sync_antigravity_file_entry(board, cache_key, path)
    if entry is None:
        return []
    return _copy_antigravity_items([item for item in entry['items'] if item.get('kind') != 'compaction'], path)


def _dialogue_offsets(items):
    """Map existing CLI continuation offsets, which count dialogue items only."""
    return [0] + [index + 1 for index, item in enumerate(items) if item.get('kind') != 'compaction']


def read_antigravity_transcript(board, session_id):
    """Read and splice the root Antigravity transcript with any bound CLI continuations."""
    with _session_transcript_lock(board, session_id):
        with board.lock:
            task = dict(board.sessions.get(session_id) or {})
            hints = dict(getattr(board, 'antigravity_transcripts', {}))
        native = task.get('native_session_id')
        open_turn = bool(task.get('status') == 'running')
        root_path = antigravity_sessions.find_transcript(native, hints.get(session_id)) if native else None
        cont = cli_continuations.get(session_id)
        chain = (cont or {}).get('cli_chain') or []
        if root_path is None and not chain:
            return {'messages': [], 'revision': 0, 'source': 'antigravity_transcript'}
        root_entry = _sync_antigravity_file_entry(board, (session_id, None), root_path) if root_path else None
        resolved_segs = []
        seg_sigs = []
        for seg in chain:
            cli_id = seg.get('cli_id')
            if not cli_id:
                continue
            child_sid = seg.get('child_session_id') or session_hosts.canonical('antigravity', cli_id)
            child_path = antigravity_sessions.find_transcript(cli_id, hints.get(child_sid))
            if child_path is None:
                continue
            child_entry = _sync_antigravity_file_entry(board, (session_id, cli_id), child_path)
            start = max(0, int(seg.get('fork_msg_count') or 0))
            end = seg.get('child_end_msg')
            anchor = int(seg.get('app_anchor_count') or 0)
            seg_sigs.append((
                str(child_path),
                child_sid,
                child_entry['offset'],
                len(child_entry['items']),
                child_entry.get('file_stamp'),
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
            root_entry.get('file_stamp') if root_entry else None,
            root_entry.get('gen', 0) if root_entry else 0,
        )
        cache_key = (
            'antigravity',
            root_sig,
            tuple(seg_sigs),
            str(task.get('cwd') or ''),
            str(paths.DATA_DIR),
            str(Path.home()),
            bool(task.get('created_by_board')),
            str(task.get('desktop_local_id') or ''),
            str(task.get('endpoint') or ''),
        )
        metrics_version = transcript_metrics_version(task) if not open_turn else None
        cached = get_formatted_transcript(board, session_id, cache_key)
        if cached is not None:
            phased_version, phased = cached['phased_by_open'].get(open_turn, (None, None))
            if phased is None or phased_version != metrics_version:
                msgs = antigravity_sessions.with_phases(cached['formatted'], open_turn)
                cur_metrics, mrev = attach_turn_metrics(
                    msgs,
                    open_turn=open_turn,
                    fallback_turn_started_at=task.get('turn_started_at') or task.get('prompt_at'),
                    fallback_last_duration_ms=task.get('last_turn_duration_ms'),
                    fallback_last_tokens=task.get('current_turn_tokens') if open_turn else task.get('last_turn_tokens'),
                    fallback_last_usage=task.get('current_turn_usage') if open_turn else task.get('last_turn_usage'),
                )
                phased = (msgs, transcript_revision(msgs, open_turn) + mrev, cur_metrics)
                phased_by_open = dict(cached['phased_by_open'])
                phased_by_open[open_turn] = (metrics_version, phased)
                put_formatted_transcript(board, session_id, cache_key, dict(cached, phased_by_open=phased_by_open))
            messages, revision, cur_metrics = phased
            res = {'messages': list(messages), 'revision': revision, 'source': 'antigravity_transcript'}
            if cur_metrics:
                res['current_turn_metrics'] = dict(cur_metrics)
            return res

        root_items = _copy_antigravity_items(root_entry['items'], root_path) if root_entry else []
        root_offsets = _dialogue_offsets(root_items)
        segment_pairs = []
        for seg, child_entry, child_path, start, end in resolved_segs:
            child_items = _copy_antigravity_items(child_entry['items'], child_path)
            child_offsets = _dialogue_offsets(child_items)
            if start >= len(child_offsets):
                continue
            stop = child_offsets[max(0, min(end, len(child_offsets) - 1))] if isinstance(end, int) else None
            anchor = max(0, int(seg.get('app_anchor_count') or 0))
            offset = root_offsets[min(anchor, len(root_offsets) - 1)]
            segment_pairs.append((dict(seg, app_anchor_count=offset), child_items[child_offsets[start]:stop]))
        merged_items = cli_continuations.splice_segments(root_items, segment_pairs)
        formatted = []
        images_map = {}
        for message_index, item in enumerate(merged_items):
            if item.get('kind') == 'compaction':
                formatted.append({
                    **{key: item[key] for key in ('role', 'kind', 'timestamp', 'text')},
                    'compaction_meta': dict(item['compaction_meta']),
                })
                continue
            item_path = item.get('_path') or root_path
            images = []
            for (uri, media_type) in item['images']:
                image_index = len(images)
                images_map[message_index, image_index] = ('antigravity', uri, media_type)
                images.append({'url': f'/api/sessions/{session_id}/images/{message_index}/{image_index}', 'alt': f'图片 {image_index + 1}'})
            (text, quote, stage) = (cli_continuations.strip_handoff(item['text'] or ''), None, None)
            if item['role'] == 'assistant' and '<tower-goal-snapshot>' in text:
                text = strip_goal_snapshots(text)
                if not text and not item.get('tool_steps'):
                    continue
            refs = extract_referenced_sessions(text) if item['role'] == 'user' else []
            if item['role'] == 'user' and (
                item.get('board') or item.get('via_cli') or item.get('from_board')
                or any(marker in (text or '') for marker in (
                    BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, SESSION_REFS_START, VISUAL_GUIDANCE_START,
                    REPLY_STYLE_START, '<待确认的用户需求>', '引用消息（JSON 数据）：',
                ))
            ):
                (text, quote, stage, board_images) = presented_prompt(text)
                images.extend(board_images)
            elif item['role'] == 'user':
                text = strip_prompt_prefixes(text)
            if item['role'] == 'user' and not text and not images:
                continue
            actual_idx = len(formatted)
            if actual_idx != message_index:
                for image_index in range(len(images)):
                    if (message_index, image_index) in images_map:
                        images_map[actual_idx, image_index] = images_map.pop((message_index, image_index))
                        images[image_index]['url'] = f'/api/sessions/{session_id}/images/{actual_idx}/{image_index}'
            (inline_images, locations) = capture_images(text, session_id, item['timestamp'], actual_idx, len(images), paths.DATA_DIR, cwd=task.get('cwd'))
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
                'tool_only': item.get('tool_only', False),
                'asks_question': bool(item.get('asks_question')),
                'turn_end': bool(item.get('turn_end')),
                'stream_continued': bool(item.get('stream_continued')),
            }
            if item.get('tool_steps'):
                msg['tool_steps'] = [dict(step) for step in item['tool_steps']]
            if refs:
                msg['referenced_sessions'] = refs
            if isinstance(item.get('_usage'), dict):
                msg['_usage'] = dict(item['_usage'])
                if item.get('_usage_key') is not None:
                    msg['_usage_key'] = item['_usage_key']
            if item['role'] == 'assistant':
                is_cli = (
                    bool(item.get('via_cli'))
                    or (bool(item_path) and 'antigravity-cli' in Path(item_path).parts)
                    or (
                        item_path is None
                        and (
                            task.get('endpoint') == 'antigravity_cli'
                            or (task.get('endpoint') is None and bool(task.get('created_by_board')))
                        )
                    )
                )
                msg['reply_source'] = 'cli' if is_cli else 'app'
            if item.get('workflow_trigger'):
                msg['workflow_trigger'] = True
            if item.get('scheduled_turn'):
                msg['scheduled_turn'] = True
            if item.get('request_id'):
                msg['request_id'] = item['request_id']
            formatted.append(msg)
        publish_transcript_images(board, session_id, root_path, formatted, images_map)
        messages = antigravity_sessions.with_phases(formatted, open_turn)
        cur_metrics, mrev = attach_turn_metrics(
            messages,
            open_turn=open_turn,
            fallback_turn_started_at=task.get('turn_started_at') or task.get('prompt_at'),
            fallback_last_duration_ms=task.get('last_turn_duration_ms'),
            fallback_last_tokens=task.get('current_turn_tokens') if open_turn else task.get('last_turn_tokens'),
            fallback_last_usage=task.get('current_turn_usage') if open_turn else task.get('last_turn_usage'),
        )
        revision = transcript_revision(messages, open_turn) + mrev
        put_formatted_transcript(board, session_id, cache_key, {
            'formatted': formatted,
            'images_map': images_map,
            'phased_by_open': {open_turn: (metrics_version, (messages, revision, cur_metrics))},
        })
        res = {'messages': list(messages), 'revision': revision, 'source': 'antigravity_transcript'}
        if cur_metrics:
            res['current_turn_metrics'] = dict(cur_metrics)
        return res
