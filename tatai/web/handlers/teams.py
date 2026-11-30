"""HTTP handlers for Multi-Agent Team Presets, Role Library, new Team Sessions,
in-place single-session upgrades, runtime roster edits, and checkpoint continuations."""
import json
import os
from pathlib import Path
import time
import uuid

from app_server_bridge import query_app_server
import claude_launch
import folder_picker

from tatai import paths
from tatai.core import team_orchestrator, teams
from tatai.core.observed import persist_observed
from tatai.core.transcripts import read_transcript
from tatai.core.uploads import adopt_draft_images, draft_images
from tatai.core.workspace import chat_folder
from tatai.web.limits import MAX_PROMPT_BODY, MAX_PROMPT_CHARS


def _resolve_team_workspace_root(payload):
    """Resolve `cwd` folder for a new Team Session from `chat`, `folderPath`, or `projectId`."""
    if payload.get('chat') is True:
        return chat_folder(), '纯聊天'
    if payload.get('folderPath') is not None:
        folder = folder_picker.target_folder(payload.get('folderPath'), payload.get('newFolder'))
        return folder, Path(folder).name or '本地任务'
    project_id = payload.get('projectId')
    if isinstance(project_id, str) and project_id:
        if os.path.isdir(project_id) and folder_picker.inside_home(project_id) is not None:
            real = os.path.realpath(project_id)
            return real, Path(real).name or '本地任务'
        res = query_app_server([('project/read', {'projectId': project_id})], experimental=True)[0]
        if 'error' not in res:
            proj = res.get('project') or res
            roots = proj.get('roots') or []
            root = next((x.get('path') for x in roots if isinstance(x, dict) and isinstance(x.get('path'), str)), None)
            if root and os.path.isdir(root):
                return root, proj.get('name') or Path(root).name or '本地任务'
    raise ValueError('请选择有效的项目或工作区文件夹')


class TeamHandlers:
    """Multi-Agent Team catalog CRUD, new Team Session creation, and session-level team actions."""

    def handle_get_teams_catalog(self):
        try:
            catalog = teams.load_catalog()
        except Exception as exc:
            self.send_json(503, {'error': str(exc)[:300]})
            return
        self.send_json(200, catalog)

    def handle_put_teams_catalog(self):
        try:
            payload = self.read_browser_json(256 * 1024)
            catalog = teams.save_catalog(payload)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        except OSError as exc:
            self.send_json(503, {'error': str(exc)[:300]})
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, **catalog})

    def handle_create_team_session(self, payload):
        try:
            prompt = (payload.get('prompt') or '').strip()
            images = draft_images(payload.get('draftId'), payload.get('image_ids'))
            if not prompt and not images:
                raise ValueError('请输入任务内容或添加图片')
            if len(prompt) > MAX_PROMPT_CHARS:
                raise ValueError(f'任务内容不能超过 {MAX_PROMPT_CHARS} 字')
            raw_team = payload.get('team')
            if not isinstance(raw_team, dict):
                catalog = teams.load_catalog()
                presets = catalog.get('presets') or []
                preset_id = payload.get('presetId')
                chosen = next((p for p in presets if p['id'] == preset_id), None) or (presets[0] if presets else None)
                if not chosen:
                    raise ValueError('请先配置至少一个协同编队')
                raw_team = chosen
            team_cfg = teams.validate_team_config(raw_team)
            root, project_name = _resolve_team_workspace_root(payload)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, OSError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return

        uses_claude = any(r['host'] == 'claude' for r in team_cfg['roles'])
        if uses_claude and root and not claude_launch.is_trusted(root):
            if payload.get('trustFolder') is True or payload.get('chat') is True:
                try:
                    claude_launch.ensure_trusted_folder(root)
                except OSError as exc:
                    self.send_json(503, {'error': f'写入 Claude 目录信任失败：{exc}'})
                    return
            else:
                self.send_json(400, {'error': '编队中包含 Claude 角色，请先勾选“我信任这个文件夹”'})
                return

        session_id = str(uuid.uuid4())
        lead_host = team_cfg['roles'][0]['host']
        now = time.time()
        adopted_paths = adopt_draft_images(images, session_id)
        image_ids = [p.name for p in adopted_paths]
        title = (prompt or '查看图片').splitlines()[0][:120]

        session_row = {
            'session_id': session_id,
            'provider': lead_host,
            'is_team_root': True,
            'title': title,
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'running',
            'prompt_at': now,
            'project_name': project_name,
            'cwd': root,
            'last_event': 'team_created',
            'created_by_board': True,
            'observed_by_board': True,
            'status_pending': False,
            'origin': 'board',
            'endpoint': f'{lead_host}_cli',
        }
        with self.server.lock:
            self.server.sessions[session_id] = session_row
            try:
                self.server.save_created_threads()
            except OSError:
                pass
            persist_observed(self.server)

        teams.enable_team_session(session_id, team_cfg)
        try:
            team_orchestrator.start_team_turn(
                self.server,
                session_id,
                prompt=prompt,
                image_paths=adopted_paths,
                image_ids=image_ids,
            )
        except Exception as exc:
            self.send_json(503, {'error': f'启动协同编队失败：{str(exc)[:300]}'})
            return

        self.send_json(201, {
            'threadId': session_id,
            'hostId': 'team',
            'pending': False,
            'team': teams.public_session_info(session_id),
        })

    def handle_session_team_action(self, session_id):
        try:
            payload = self.read_browser_json(MAX_PROMPT_BODY)
            if not isinstance(payload, dict):
                raise ValueError('无效请求')
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': '无效请求格式'})
            return

        with self.server.lock:
            task = dict(self.server.sessions.get(session_id) or {})
        if not task:
            self.send_json(404, {'error': '会话不存在'})
            return

        action = payload.get('action') or 'enable'
        try:
            if action == 'enable':
                if task.get('status') == 'running' and not teams.is_team_session(session_id):
                    self.send_json(409, {'error': '请等待当前单模型轮次执行完毕后再开启多 Agent 协作'})
                    return
                raw_team = payload.get('team')
                if not isinstance(raw_team, dict):
                    raise ValueError('请选择或配置协同编队')
                team_cfg = teams.validate_team_config(raw_team)
                cwd = task.get('cwd') or ''
                if any(r['host'] == 'claude' for r in team_cfg['roles']) and cwd and not claude_launch.is_trusted(cwd):
                    if payload.get('trustFolder') is True:
                        claude_launch.ensure_trusted_folder(cwd)
                    else:
                        self.send_json(400, {'error': '编队中包含 Claude 角色，请勾选“信任当前项目目录”后再开启'})
                        return
                already_team = teams.is_team_session(session_id)
                if already_team:
                    info = teams.update_team_session_config(session_id, team_cfg)
                else:
                    baseline = (read_transcript(self.server, session_id) or {}).get('messages') or []
                    info = teams.enable_team_session(
                        session_id,
                        team_cfg,
                        baseline_messages=baseline,
                        bind_role_id=payload.get('bind_role_id'),
                        bind_worker_sid=session_id,
                        bind_provider=task.get('provider'),
                        bind_native_id=task.get('native_session_id') or session_id,
                    )
                followup_prompt = (payload.get('prompt') or '').strip()
                if followup_prompt:
                    team_orchestrator.start_team_turn(self.server, session_id, prompt=followup_prompt)
                self.server.bump_event_seq()
                self.send_json(200, {'ok': True, 'team': info})
                return

            if action == 'update':
                if not teams.is_team_session(session_id):
                    self.send_json(400, {'error': '当前会话尚未开启多 Agent 协作'})
                    return
                info = teams.update_team_session_config(session_id, payload.get('team') or {})
                self.server.bump_event_seq()
                self.send_json(200, {'ok': True, 'team': info})
                return

            if action == 'continue_checkpoint':
                if not teams.is_team_session(session_id):
                    self.send_json(400, {'error': '当前会话未处于阶段确认状态'})
                    return
                note = (payload.get('note') or '').strip()
                harness_override = str(payload.get('harness_override') or '').strip().lower()
                if harness_override not in {'', 'cli', 'app'}:
                    self.send_json(400, {'error': '无效的通道覆盖选项'})
                    return
                req_id = team_orchestrator.start_team_turn(
                    self.server,
                    session_id,
                    prompt=note,
                    resume_checkpoint=True,
                    harness_override=harness_override or None,
                )
                self.send_json(202, {'ok': True, 'client_request_id': req_id, 'team': teams.public_session_info(session_id)})
                return

            if action == 'disable':
                if not teams.is_team_session(session_id):
                    self.send_json(400, {'error': '当前会话未处于多 Agent 协作模式'})
                    return
                if team_orchestrator.is_team_run_active(session_id):
                    self.send_json(409, {'error': '请先停止当前正在运行的协同任务，再退出多 Agent 模式'})
                    return
                if task.get('is_team_root'):
                    self.send_json(400, {'error': '从零新建的多 Agent 会话没有底层单模型原会话，如需单模型请直接新建普通会话'})
                    return
                teams.disable_team_session(session_id)
                with self.server.lock:
                    self.server.transcripts.pop(session_id, None)
                    cur_t = self.server.sessions.get(session_id)
                    if cur_t:
                        cur_t['updated_at'] = time.time()
                self.server.bump_event_seq()
                self.send_json(200, {'ok': True, 'team': None})
                return

            if action == 'retry':
                if not teams.is_team_session(session_id):
                    self.send_json(400, {'error': '当前会话尚未开启多 Agent 协作'})
                    return
                info = teams.get_team_session(session_id) or {}
                st = info.get('state') or {}
                retry_prompt = (payload.get('prompt') or st.get('last_user_prompt') or '').strip()
                if not retry_prompt:
                    entries = teams.list_ledger_entries(session_id)
                    last_user = next((e for e in reversed(entries) if e.get('entry_kind') == 'user'), None)
                    retry_prompt = (last_user.get('text') or '').strip() if last_user else ''
                if not retry_prompt:
                    self.send_json(400, {'error': '找不到可重试的上一条指令'})
                    return
                req_id = team_orchestrator.start_team_turn(
                    self.server,
                    session_id,
                    prompt=retry_prompt,
                    record_user_entry=False,
                )
                self.send_json(202, {'ok': True, 'client_request_id': req_id, 'team': teams.public_session_info(session_id)})
                return

            self.send_json(400, {'error': f'未知操作：{action}'})
        except ValueError as exc:
            self.send_json(400, {'error': str(exc)[:300]})
        except RuntimeError as exc:
            self.send_json(409, {'error': str(exc)[:300]})
        except Exception as exc:
            self.send_json(503, {'error': str(exc)[:300]})
