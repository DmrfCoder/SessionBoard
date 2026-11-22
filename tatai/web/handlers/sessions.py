"""HTTP handlers for the session list: projects, image uploads, read and archive marks, outbox dismissal."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

from app_server_bridge import query_app_server
import followup_outbox

from tatai import paths
from tatai.core.outbox import _synthetic_followup_id
from tatai.core.uploads import IMAGE_FORMATS, MAX_IMAGE_BYTES, prune_drafts
from tatai.core.workspace import chat_folder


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
        if self.headers.get('Origin') != f'http://{paths.HOST}:{paths.PORT}':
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
        if draft and len(list(directory.iterdir())) >= 8:
            self.send_json(413, {'error': '一次最多附 4 张图片'})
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
            self.read_browser_json(1024)
            known = self.server.mark_read(session_id)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        self.send_json(200 if known else 404, {'ok': True} if known else {'error': 'task not observed'})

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
