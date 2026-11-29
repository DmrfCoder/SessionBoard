"""HTTP handlers for the session list: projects, image uploads, read and archive marks, outbox dismissal,
and in-web file previews."""
import errno
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import antigravity_sessions
from app_server_bridge import query_app_server
import cli_continuations
import file_preview
import followup_outbox

from tatai import paths
from tatai.core.outbox import _synthetic_followup_id
from tatai.core.uploads import IMAGE_FORMATS, MAX_IMAGE_BYTES, MAX_MESSAGE_IMAGES, prune_drafts
from tatai.core.workspace import chat_folder

PINNED_SESSIONS_FILENAME = 'pinned-sessions.json'
CUSTOM_TITLES_FILENAME = 'custom-titles.json'
UI_PREFERENCES_FILENAME = 'ui-preferences.json'
_UI_PREF_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


def normalize_computer_order(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError('computer_order')
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or not _UI_PREF_ID_RE.fullmatch(cleaned) or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= 32:
            break
    return out


def load_ui_preferences(board):
    """Return the persisted board UI preferences (e.g. multi-computer tab order), lazily loaded from disk."""
    prefs_path = paths.DATA_DIR / UI_PREFERENCES_FILENAME
    with board.lock:
        prefs = getattr(board, 'ui_preferences', None)
        loaded_path = getattr(board, '_ui_preferences_path', None)
        if prefs is None or loaded_path != prefs_path:
            prefs = {'computer_order': [], 'computer_order_updated_at': 0}
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
            fd = -1
            try:
                fd = os.open(str(prefs_path), flags)
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 256 * 1024:
                    with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                        fd = -1
                        raw = json.load(handle)
                    if isinstance(raw, dict):
                        order = normalize_computer_order(raw.get('computer_order'))
                        raw_ts = raw.get('computer_order_updated_at', 0)
                        ts = int(raw_ts) if isinstance(raw_ts, (int, float)) and raw_ts > 0 else 0
                        prefs = {'computer_order': order, 'computer_order_updated_at': ts}
            except (OSError, ValueError):
                prefs = {'computer_order': [], 'computer_order_updated_at': 0}
            finally:
                if fd >= 0:
                    os.close(fd)
            board.ui_preferences = prefs
            board._ui_preferences_path = prefs_path
        return {
            'computer_order': list(prefs.get('computer_order') or []),
            'computer_order_updated_at': int(prefs.get('computer_order_updated_at') or 0),
        }


def save_ui_preferences(board, computer_order=None, computer_order_updated_at=None):
    """Persist board UI preferences with last-write-wins timestamp semantics and notify watching streams."""
    order = normalize_computer_order(computer_order)
    if computer_order_updated_at is None:
        incoming_ts = int(time.time() * 1000)
    elif isinstance(computer_order_updated_at, (int, float)) and computer_order_updated_at > 0:
        incoming_ts = int(computer_order_updated_at)
    else:
        raise ValueError('computer_order_updated_at')
    prefs_path = paths.DATA_DIR / UI_PREFERENCES_FILENAME
    changed = False
    with board.lock:
        current = load_ui_preferences(board)
        cur_ts = int(current.get('computer_order_updated_at') or 0)
        cur_order = list(current.get('computer_order') or [])
        if incoming_ts < cur_ts:
            return current, False
        if incoming_ts == cur_ts and order == cur_order:
            return current, False
        next_prefs = {
            'computer_order': order,
            'computer_order_updated_at': incoming_ts,
        }
        prefs_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            existing = os.lstat(str(prefs_path))
            if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                raise PermissionError('refusing unsafe ui-preferences target')
        except FileNotFoundError:
            pass
        temporary = prefs_path.with_name(f'.{prefs_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_CLOEXEC', 0)
        )
        descriptor = os.open(str(temporary), flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                descriptor = -1
                json.dump(next_prefs, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
        os.replace(temporary, prefs_path)
        board.ui_preferences = next_prefs
        board._ui_preferences_path = prefs_path
        changed = True
    if changed:
        events = getattr(board, 'events', None)
        if events is not None:
            with events:
                board.event_seq = getattr(board, 'event_seq', 0) + 1
                events.notify_all()
    return {
        'computer_order': list(order),
        'computer_order_updated_at': incoming_ts,
    }, changed


def normalize_custom_title(raw):
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise ValueError('title')
    return ' '.join(raw.split())[:120]


def load_custom_titles(board):
    """Return the in-memory {session_id: custom_title} map on `board`, lazily loaded from disk."""
    titles_path = paths.DATA_DIR / CUSTOM_TITLES_FILENAME
    with board.lock:
        titles = getattr(board, 'custom_titles', None)
        loaded_path = getattr(board, '_custom_titles_path', None)
        if titles is None or loaded_path != titles_path:
            titles = {}
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
            fd = -1
            try:
                fd = os.open(str(titles_path), flags)
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 4 * 1024 * 1024:
                    with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                        fd = -1
                        raw = json.load(handle)
                    if isinstance(raw, dict):
                        for sid, val in raw.items():
                            if isinstance(sid, str) and isinstance(val, str):
                                cleaned = ' '.join(val.split())[:120]
                                if cleaned:
                                    titles[sid] = cleaned
            except (OSError, ValueError):
                titles = {}
            finally:
                if fd >= 0:
                    os.close(fd)
            board.custom_titles = titles
            board._custom_titles_path = titles_path
        return dict(titles)


def set_custom_session_title(board, session_id, title):
    """Persist a board-only custom title for an observed session and advance `event_seq` for live sync."""
    normalized = normalize_custom_title(title)
    titles_path = paths.DATA_DIR / CUSTOM_TITLES_FILENAME
    with board.lock:
        task = board.sessions.get(session_id)
        if task is None:
            return False, None, ''
        load_custom_titles(board)
        titles = board.custom_titles
        if normalized:
            titles[session_id] = normalized
        else:
            titles.pop(session_id, None)
        titles_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            existing = os.lstat(str(titles_path))
            if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                raise PermissionError('refusing unsafe custom-titles target')
        except FileNotFoundError:
            pass
        temporary = titles_path.with_name(f'.{titles_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_CLOEXEC', 0)
        )
        descriptor = os.open(str(temporary), flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                descriptor = -1
                json.dump(titles, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
        os.replace(temporary, titles_path)
        auto_title = task.get('title') or ''
        custom_title = titles.get(session_id) or None
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()
    return True, custom_title, auto_title


def load_pinned_sessions(board):
    """Return the in-memory {session_id: pinned_at} map on `board`, lazily loaded from disk."""
    pinned_path = paths.DATA_DIR / PINNED_SESSIONS_FILENAME
    with board.lock:
        marks = getattr(board, 'pinned_sessions', None)
        loaded_path = getattr(board, '_pinned_sessions_path', None)
        if marks is None or loaded_path != pinned_path:
            marks = {}
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
            fd = -1
            try:
                fd = os.open(str(pinned_path), flags)
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 4 * 1024 * 1024:
                    with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                        fd = -1
                        raw = json.load(handle)
                    if isinstance(raw, dict):
                        marks = {
                            sid: float(ts)
                            for sid, ts in raw.items()
                            if isinstance(sid, str) and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                        }
            except (OSError, ValueError):
                marks = {}
            finally:
                if fd >= 0:
                    os.close(fd)
            board.pinned_sessions = marks
            board._pinned_sessions_path = pinned_path
        return dict(marks)


def set_pinned_session(board, session_id, pinned):
    """Persist pin state for an observed session and advance `event_seq` for live cross-device sync."""
    pinned_path = paths.DATA_DIR / PINNED_SESSIONS_FILENAME
    with board.lock:
        if session_id not in board.sessions:
            return False, None
        load_pinned_sessions(board)
        marks = board.pinned_sessions
        if pinned:
            ts = marks.get(session_id)
            if not isinstance(ts, (int, float)):
                ts = time.time()
            marks[session_id] = float(ts)
        else:
            marks.pop(session_id, None)
            ts = None
        pinned_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            existing = os.lstat(str(pinned_path))
            if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                raise PermissionError('refusing unsafe pinned-sessions target')
        except FileNotFoundError:
            pass
        temporary = pinned_path.with_name(f'.{pinned_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_CLOEXEC', 0)
        )
        descriptor = os.open(str(temporary), flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                descriptor = -1
                json.dump(marks, output)
                output.flush()
                os.fsync(output.fileno())
        except BaseException:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
        os.replace(temporary, pinned_path)
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()
    return True, ts


class SessionHandlers:
    """Session list side: projects, image uploads, read and archive marks, dismissing outbox entries."""

    def handle_projects(self):
        try:
            chat = chat_folder()
            projects = []
            cursor = None
            for _ in range(20):
                params = {'limit': 100}
                if cursor:
                    params['cursor'] = cursor
                result = query_app_server([('project/list', params)], experimental=True)[0]
                if 'error' in result:
                    raise RuntimeError(result['error'])
                for item in result.get('data', []):
                    roots = item.get('roots') or []
                    root = next((x.get('path') for x in roots if isinstance(x, dict) and isinstance(x.get('path'), str)), None)
                    if root and os.path.isdir(root) and root != chat:  # the chat folder has its own option
                        projects.append({'projectId': item['id'], 'name': item.get('name') or Path(root).name, 'rootPath': root, 'isGitRepository': os.path.exists(os.path.join(root, '.git'))})
                cursor = result.get('nextCursor')
                if not cursor:
                    break
            self.send_json(200, {'projects': projects})
        except Exception as exc:
            self.send_json(503, {'error': f'暂时无法读取项目：{str(exc)[:300]}'})

    def handle_image_upload(self, session_id, draft=False):
        if not draft:
            with self.server.lock:
                known = session_id in self.server.sessions
            if not known:
                self.send_json(404, {'error': '任务未被看板收录'})
                return
        if not self.valid_write_origin():
            self.send_json(403, {'error': '来源无效'})
            return
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0]
        image_format = IMAGE_FORMATS.get(content_type)
        if image_format is None:
            self.send_json(415, {'error': '请选择 JPEG、PNG、WebP、GIF 或 HEIC 图片'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if not 0 < length <= MAX_IMAGE_BYTES:
            self.send_json(413, {'error': '单张图片不能超过 8 MB'})
            return
        image = self.rfile.read(length)
        (extension, valid) = image_format
        if len(image) != length or not valid(image):
            self.send_json(400, {'error': '图片内容无效'})
            return
        if draft:
            prune_drafts()
        directory = (paths.DRAFTS_DIR if draft else paths.UPLOADS_DIR) / session_id
        directory.mkdir(mode=448, parents=True, exist_ok=True)
        if draft and len(list(directory.iterdir())) >= MAX_MESSAGE_IMAGES * 2:
            self.send_json(413, {'error': f'一次最多附 {MAX_MESSAGE_IMAGES} 张图片'})
            return
        image_id = secrets.token_urlsafe(18) + '.' + ('jpg' if extension == 'heic' else extension)
        image_path = directory / image_id
        if extension == 'heic':
            original = image_path.with_suffix('.heic')
            try:
                with original.open('xb') as output:
                    os.chmod(original, 384)
                    output.write(image)
                subprocess.run(['/usr/bin/sips', '-s', 'format', 'jpeg', str(original), '--out', str(image_path)], check=True, capture_output=True, timeout=30)
                os.chmod(image_path, 384)
                if image_path.stat().st_size > MAX_IMAGE_BYTES or not image_path.read_bytes().startswith(b'\xff\xd8\xff'):
                    raise ValueError('converted image invalid')
            except (OSError, subprocess.SubprocessError, ValueError):
                image_path.unlink(missing_ok=True)
                self.send_json(400, {'error': 'HEIC 图片转换失败，请改用 JPEG'})
                return
            finally:
                original.unlink(missing_ok=True)
        else:
            with image_path.open('xb') as output:
                os.chmod(image_path, 384)
                output.write(image)
        self.send_json(201, {'image_id': image_id, 'url': f'/api/sessions/{session_id}/uploads/{image_id}'})

    def handle_read(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            if isinstance(payload, dict) and 'custom_title' in payload:
                known, custom_title, auto_title = set_custom_session_title(
                    self.server, session_id, payload['custom_title']
                )
                if not known:
                    self.send_json(404, {'error': 'task not observed'})
                    return
                if payload.get('mark_read', True) is not False:
                    self.server.mark_read(session_id)
                self.send_json(200, {
                    'ok': True,
                    'title': custom_title or auto_title,
                    'custom_title': custom_title,
                    'auto_title': auto_title,
                })
                return
            known = self.server.mark_read(session_id)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        self.send_json(200 if known else 404, {'ok': True} if known else {'error': 'task not observed'})

    def handle_title(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            if not isinstance(payload, dict) or 'title' not in payload:
                raise ValueError('title')
            known, custom_title, auto_title = set_custom_session_title(
                self.server, session_id, payload['title']
            )
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        if not known:
            self.send_json(404, {'error': 'task not observed'})
            return
        self.send_json(200, {
            'ok': True,
            'title': custom_title or auto_title,
            'custom_title': custom_title,
            'auto_title': auto_title,
        })

    def handle_archive(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            archived = payload.get('archived') if isinstance(payload, dict) else None
            if not isinstance(archived, bool):
                raise ValueError('archived')
            known = self.server.set_archived(session_id, archived)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        self.send_json(200 if known else 404, {'ok': True, 'archived': archived} if known else {'error': 'task not observed'})

    def handle_pin_session(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            pinned = payload.get('pinned') if isinstance(payload, dict) else None
            if not isinstance(pinned, bool):
                raise ValueError('pinned')
            known, pinned_at = set_pinned_session(self.server, session_id, pinned)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        if not known:
            self.send_json(404, {'error': 'task not observed'})
            return
        body = {'ok': True, 'pinned': pinned}
        if pinned and pinned_at is not None:
            body['pinned_at'] = pinned_at
        self.send_json(200, body)

    def _handle_dismiss_outbox(self, session_id, dismiss_id):
        if not isinstance(dismiss_id, str) or not re.fullmatch('[A-Za-z0-9_.:-]{1,120}', dismiss_id):
            self.send_json(400, {'error': '无效的追问 ID'})
            return
        with self.server.lock:
            known = session_id in self.server.sessions
            state = self.server.followups.get(session_id) if known else None
            in_mem_match = bool(
                state and (
                    state.get('client_request_id') == dismiss_id
                    or _synthetic_followup_id(session_id, state) == dismiss_id
                )
            )
            in_mem_active = bool(
                in_mem_match and state.get('status') in {'waiting_session', 'waiting_relay', 'starting', 'running', 'needs_approval'}
            )
        if not known:
            self.send_json(404, {'error': '任务未被看板收录'})
            return
        if in_mem_active:
            self.send_json(409, {'error': '只能移除失败或已取消的追问'})
            return
        outcome = followup_outbox.dismiss(session_id, dismiss_id)
        if outcome == 'active':
            self.send_json(409, {'error': '只能移除失败或已取消的追问'})
            return
        if in_mem_match:
            with self.server.lock:
                state = self.server.followups.get(session_id)
                if state and (
                    state.get('client_request_id') == dismiss_id
                    or _synthetic_followup_id(session_id, state) == dismiss_id
                ) and state.get('status') in {'failed', 'canceled'}:
                    state.update(status='dismissed', error=None, notice=None, dismissed=True, updated_at=time.time())
        self.send_json(200, {'ok': True, 'dismissed': dismiss_id})

    def _session_file_preview_context(self, session_id):
        with self.server.lock:
            task = self.server.sessions.get(session_id)
            task_snap = dict(task) if task else None
        if task_snap is None:
            return None, None
        child_ids = []
        cont = cli_continuations.get(session_id)
        if cont:
            if isinstance(cont.get('active_cli_id'), str) and cont['active_cli_id']:
                child_ids.append(cont['active_cli_id'])
            for entry in cont.get('cli_chain') or ():
                cid = entry.get('cli_id') if isinstance(entry, dict) else None
                if isinstance(cid, str) and cid and cid not in child_ids:
                    child_ids.append(cid)
        return task_snap, child_ids

    def handle_file_preview(self, session_id):
        task_snap, child_ids = self._session_file_preview_context(session_id)
        if task_snap is None:
            self.send_json(404, {'error': 'task not observed'})
            return
        query = parse_qs(urlsplit(self.path).query)
        raw_path = (query.get('path') or [''])[0]
        raw_base = (query.get('base') or [''])[0] or None
        try:
            resolved, line_start, line_end = file_preview.resolve_preview_path(
                raw_path,
                task_snap,
                base=raw_base,
                child_native_ids=child_ids,
                gemini_home=antigravity_sessions.GEMINI_HOME,
                uploads_dir=paths.UPLOADS_DIR,
                data_dir=paths.DATA_DIR,
            )
            roots_info = file_preview.session_roots(
                task_snap,
                child_native_ids=child_ids,
                gemini_home=antigravity_sessions.GEMINI_HOME,
                uploads_dir=paths.UPLOADS_DIR,
            )
            payload = file_preview.build_preview_payload(
                resolved,
                session_id,
                line_start=line_start,
                line_end=line_end,
                allowed_roots=roots_info['allowed_roots'],
                data_dir=paths.DATA_DIR,
            )
        except ValueError as exc:
            self.send_json(400, {'error': str(exc) or '无效的文件路径'})
            return
        except PermissionError as exc:
            self.send_json(403, {'error': str(exc) or '不允许预览此路径'})
            return
        except FileNotFoundError as exc:
            self.send_json(404, {'error': str(exc) or '文件或目录不存在'})
            return
        except OSError as exc:
            self.send_json(500, {'error': f'读取文件失败：{str(exc)[:200]}'})
            return
        self.send_json(200, payload)

    def handle_file_raw(self, session_id):
        task_snap, child_ids = self._session_file_preview_context(session_id)
        if task_snap is None:
            self.send_error(404)
            return
        query = parse_qs(urlsplit(self.path).query)
        raw_path = (query.get('path') or [''])[0]
        raw_base = (query.get('base') or [''])[0] or None
        download = (query.get('download') or [''])[0] in {'1', 'true', 'yes'}
        try:
            resolved, _, _ = file_preview.resolve_preview_path(
                raw_path,
                task_snap,
                base=raw_base,
                child_native_ids=child_ids,
                gemini_home=antigravity_sessions.GEMINI_HOME,
                uploads_dir=paths.UPLOADS_DIR,
                data_dir=paths.DATA_DIR,
            )
            data, content_type, extra_headers = file_preview.read_raw_file(resolved, download=download)
        except (ValueError, IsADirectoryError) as exc:
            self.send_json(400, {'error': str(exc) or '无效的文件路径'})
            return
        except PermissionError as exc:
            self.send_json(403, {'error': str(exc) or '不允许预览此路径'})
            return
        except FileNotFoundError as exc:
            self.send_json(404, {'error': str(exc) or '文件不存在'})
            return
        except OverflowError as exc:
            self.send_json(413, {'error': str(exc) or '文件过大'})
            return
        except OSError as exc:
            self.send_json(500, {'error': f'读取文件失败：{str(exc)[:200]}'})
            return
        if not download and content_type.startswith('image/'):
            self.send_cached_bytes(data, content_type, cache='private, max-age=0, must-revalidate', extra_headers=extra_headers)
        else:
            self.send_bytes(200, data, content_type, extra_headers=extra_headers)
