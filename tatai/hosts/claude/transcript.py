"""Claude transcripts: the root session spliced with the board's CLI continuations."""
import claude_sessions
import cli_continuations
from inline_images import capture_images
import session_hosts

from tatai import paths
from tatai.core.prompts import BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, presented_prompt
from tatai.core.transcript_cache import _transcript_lock, transcript_revision
from tatai.hosts.origins import apply_session_origin


def _read_claude_file_items(board, cache_key, path):
    """Incrementally parse raw Claude message items from a single JSONL file."""
    if path is None:
        return []
    file_caches = getattr(board, '_claude_file_caches', None)
    if file_caches is None:
        file_caches = board._claude_file_caches = {}
    entry = file_caches.get(cache_key)
    if entry is None or entry['path'] != path:
        entry = {'path': path, 'offset': 0, 'items': [], 'last_entrypoint': None}
        file_caches[cache_key] = entry
    try:
        if path.stat().st_size < entry['offset']:
            entry.update(offset=0, items=[], last_entrypoint=None)
    except OSError:
        return [dict(item, _path=path) for item in entry['items']]
    new_items, entry['offset'] = claude_sessions.read_messages(
        path, entry['offset'], last_entrypoint=entry.get('last_entrypoint'), state=entry
    )
    entry['items'].extend(new_items)
    return [dict(item, _path=path) for item in entry['items']]


def read_claude_transcript(board, session_id):
    """Read and splice the root Claude transcript with any forked board CLI continuations."""
    with board.lock:
        task = dict(board.sessions.get(session_id) or {})
        hints = dict(getattr(board, 'claude_transcripts', {}))
    native = task.get('native_session_id')
    open_turn = task.get('status') == 'running'
    root_path = claude_sessions.find_transcript(native, hints.get(session_id)) if native else None
    cont = cli_continuations.get(session_id)
    chain = (cont or {}).get('cli_chain') or []
    if root_path is None and not chain:
        return {'messages': [], 'revision': 0, 'source': 'claude_transcript'}
    with _transcript_lock(board):
        root_items = _read_claude_file_items(board, f'claude:{session_id}:root', root_path) if root_path else []
        first_ep = next((item.get('entrypoint') for item in root_items if item.get('entrypoint')), None)
        if first_ep:
            with board.lock:
                live_task = (getattr(board, 'sessions', None) or {}).get(session_id)
                if live_task is not None:
                    apply_session_origin(live_task, entrypoint=first_ep)
        segment_pairs = []
        for idx, seg in enumerate(chain):
            cli_id = seg.get('cli_id')
            if not cli_id:
                continue
            child_sid = seg.get('child_session_id') or session_hosts.canonical('claude', cli_id)
            child_path = claude_sessions.find_transcript(cli_id, hints.get(child_sid))
            if child_path is None:
                continue
            child_items = _read_claude_file_items(board, f'claude:{cli_id}', child_path)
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
            for (part_index, _media) in item['images']:
                image_index = len(images)
                images_map[message_index, image_index] = ('claude', item_path, item['line'], part_index)
                images.append({'url': f'/api/sessions/{session_id}/images/{message_index}/{image_index}', 'alt': f'图片 {image_index + 1}'})
            (text, quote, stage) = (cli_continuations.strip_handoff(item['text'] or ''), None, None)
            if item['role'] == 'user' and (item.get('board') or item.get('via_cli') or item.get('from_board') or BOARD_IMAGES_MARKER in (text or '') or REPLY_LANGUAGE_NOTE in (text or '') or '<待确认的用户需求>' in (text or '') or '引用消息（JSON 数据）：' in (text or '')):
                (text, quote, stage, board_images) = presented_prompt(text)
                images.extend(board_images)
            (inline_images, locations) = capture_images(text, session_id, item['timestamp'], message_index, len(images), paths.DATA_DIR)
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
            }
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
        board.transcripts[session_id] = {'path': root_path, 'offset': 0, 'messages': formatted, 'images': images_map}
        messages = claude_sessions.with_phases(formatted, open_turn)
        return {'messages': messages, 'revision': transcript_revision(messages, open_turn), 'source': 'claude_transcript'}
