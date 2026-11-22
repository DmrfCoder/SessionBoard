"""Antigravity transcripts: the root conversation spliced with the board's CLI continuations."""
from pathlib import Path

import antigravity_sessions
import cli_continuations
from inline_images import capture_images
import session_hosts

from tatai import paths
from tatai.core.prompts import BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, presented_prompt
from tatai.core.transcript_cache import _transcript_lock, transcript_revision


def _read_antigravity_file_items(board, cache_key, path):
    """Incrementally parse raw Antigravity message items from a single JSONL file."""
    if path is None:
        return []
    file_caches = getattr(board, '_agy_file_caches', None)
    if file_caches is None:
        file_caches = board._agy_file_caches = {}
    entry = file_caches.get(cache_key)
    if entry is None or entry['path'] != path:
        entry = {'path': path, 'offset': 0, 'items': []}
        file_caches[cache_key] = entry
    try:
        if path.stat().st_size < entry['offset']:
            entry.update(offset=0, items=[])
    except OSError:
        return [dict(item, _path=path) for item in entry['items']]
    new_items, entry['offset'] = antigravity_sessions.read_messages(path, entry['offset'])
    entry['items'].extend(new_items)
    return [dict(item, _path=path) for item in entry['items']]


def read_antigravity_transcript(board, session_id):
    """Read and splice the root Antigravity transcript with any bound CLI continuations."""
    with board.lock:
        task = dict(board.sessions.get(session_id) or {})
        hints = dict(getattr(board, 'antigravity_transcripts', {}))
    native = task.get('native_session_id')
    open_turn = task.get('status') == 'running'
    root_path = antigravity_sessions.find_transcript(native, hints.get(session_id)) if native else None
    cont = cli_continuations.get(session_id)
    chain = (cont or {}).get('cli_chain') or []
    if root_path is None and not chain:
        return {'messages': [], 'revision': 0, 'source': 'antigravity_transcript'}
    with _transcript_lock(board):
        root_items = _read_antigravity_file_items(board, f'agy:{session_id}:root', root_path) if root_path else []
        segment_pairs = []
        for seg in chain:
            cli_id = seg.get('cli_id')
            if not cli_id:
                continue
            child_sid = seg.get('child_session_id') or session_hosts.canonical('antigravity', cli_id)
            child_path = antigravity_sessions.find_transcript(cli_id, hints.get(child_sid))
            if child_path is None:
                continue
            child_items = _read_antigravity_file_items(board, f'agy:{cli_id}', child_path)
            start = max(0, int(seg.get('fork_msg_count') or 0))
            end = seg.get('child_end_msg')
            sliced = child_items[start:end] if isinstance(end, int) else child_items[start:]
            segment_pairs.append((seg, sliced))
        merged_items = cli_continuations.splice_segments(root_items, segment_pairs)
        formatted = []
        images_map = {}
        for message_index, item in enumerate(merged_items):
            item_path = item.get('_path') or root_path
            images = []
            for (uri, media_type) in item['images']:
                image_index = len(images)
                images_map[message_index, image_index] = ('antigravity', uri, media_type)
                images.append({'url': f'/api/sessions/{session_id}/images/{message_index}/{image_index}', 'alt': f'图片 {image_index + 1}'})
            (text, quote, stage) = (cli_continuations.strip_handoff(item['text'] or ''), None, None)
            if item['role'] == 'user' and (item.get('board') or item.get('via_cli') or item.get('from_board') or BOARD_IMAGES_MARKER in (text or '') or REPLY_LANGUAGE_NOTE in (text or '') or '<待确认的用户需求>' in (text or '') or '引用消息（JSON 数据）：' in (text or '')):
                (text, quote, stage, board_images) = presented_prompt(text)
                images.extend(board_images)
            if item['role'] == 'user' and not text and not images:
                continue
            actual_idx = len(formatted)
            if actual_idx != message_index:
                for image_index in range(len(images)):
                    if (message_index, image_index) in images_map:
                        images_map[actual_idx, image_index] = images_map.pop((message_index, image_index))
                        images[image_index]['url'] = f'/api/sessions/{session_id}/images/{actual_idx}/{image_index}'
            (inline_images, locations) = capture_images(text, session_id, item['timestamp'], actual_idx, len(images), paths.DATA_DIR)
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
            }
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
            if item.get('request_id'):
                msg['request_id'] = item['request_id']
            formatted.append(msg)
        board.transcripts[session_id] = {'path': root_path, 'offset': 0, 'messages': formatted, 'images': images_map}
        messages = antigravity_sessions.with_phases(formatted, open_turn)
        return {'messages': messages, 'revision': transcript_revision(messages, open_turn), 'source': 'antigravity_transcript'}
