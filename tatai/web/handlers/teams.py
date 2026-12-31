"""HTTP handlers for Multi-Agent Team Presets, Role Library, new Team Sessions,
in-place single-session upgrades, runtime roster edits, and checkpoint continuations."""
from contextlib import closing
import inspect
import json
import os
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit
from tatai.core.dispatch_provenance import set_session_dispatch_source, enrich_dispatch_source
import uuid

from app_server_bridge import query_app_server
import claude_launch
import folder_picker

from tatai import identity, paths
from tatai.core import hook_protocol, goal_ledger, team_orchestrator, teams, turn_triggers
from tatai.core.permissions import _scheduled_launch
from tatai.core.observed import persist_observed
from tatai.core.followup_state import session_busy, single_model_task_view
from tatai.core.prompts import append_referenced_sessions_prompt
from tatai.core.transcripts import read_raw_host_transcript
from tatai.core.session_refs import SessionRefError, build_referenced_sessions_context, resolve_launch_references
from tatai.core.uploads import adopt_draft_images, draft_images
from tatai.core.workspace import chat_folder
from tatai.web.handlers.sessions import extract_launch_topic_patch, set_session_topic
from tatai.web.limits import MAX_PROMPT_BODY, MAX_PROMPT_CHARS


def get_control_tools(handler, path=None, match=None):
    from tatai.core.orchestration import runtime_bridge
    if not handler.valid_local_tool():
        handler.send_json(403, {'ok': False, 'error': 'local_tool_required'})
        return
    try:
        result = runtime_bridge.control_tools(handler.headers.get('X-Tower-Step-Token', ''))
        handler.send_json(200, result)
    except PermissionError:
        handler.send_json(403, {'ok': False, 'tools': []})
    except Exception:
        handler.send_json(503, {'ok': False, 'error': 'control_unavailable'})


def invoke_control_tool(handler, path=None, match=None):
    from tatai.core.orchestration import desktop_auth, runtime_bridge
    if not handler.valid_local_tool():
        handler.send_json(403, {'ok': False, 'error': 'local_tool_required'})
        return
    try:
        token = (handler.headers.get('X-Tower-Step-Token') or '').strip()
        if token:
            runtime_bridge.control_tools(token)  # Authenticate before reading any payload.
            payload = handler.read_plugin_json()
            if not isinstance(payload, dict):
                raise ValueError('Expected JSON object')
            name = payload.get('name')
            arguments = payload.get('arguments')
        else:
            payload = handler.read_plugin_json()
            if not isinstance(payload, dict):
                raise ValueError('Expected JSON object')
            name = payload.get('name')
            raw_args = payload.get('arguments')
            call_id = payload.get('call_id')
            if not call_id and isinstance(raw_args, dict):
                call_id = raw_args.get('_tower_call_id')
            if not isinstance(call_id, str) or not call_id.strip():
                raise PermissionError('Missing step token or call_id')
            expected_action = (name[6:].strip() if isinstance(name, str) and name.startswith('tower_') else '')
            if not expected_action:
                raise PermissionError('Invalid tool name')
            token = desktop_auth.consume_call_ticket(call_id, expected_action=expected_action)
            if not token:
                raise PermissionError('Invalid, expired, or replayed call_id')
            if isinstance(raw_args, dict) and '_tower_call_id' in raw_args:
                arguments = {k: v for k, v in raw_args.items() if k != '_tower_call_id'}
            else:
                arguments = raw_args
        result = runtime_bridge.invoke_control(token, name, arguments)
        handler.send_json(200, result)
    except PermissionError:
        handler.send_json(403, {'ok': False, 'error': 'permission_denied'})
    except (ValueError, TypeError):
        handler.send_json(400, {'ok': False, 'validation_errors': [
            {'path': 'request', 'message': 'Expected a JSON tool invocation'}]})
    except Exception:
        handler.send_json(503, {'ok': False, 'error': 'control_unavailable'})


def _resolve_team_workspace_root(payload):
    """Resolve `cwd` folder for a new Team Session from `chat`, `folderPath`, or `projectId`."""
    if payload.get('chat') is True:
        return chat_folder(), '纯聊天'
    if payload.get('folderPath') is not None:
        folder = folder_picker.target_folder(payload.get('folderPath'), payload.get('newFolder'))
        return folder, Path(folder).name or '本地任务'
    project_id = payload.get('projectId')
    if isinstance(project_id, str) and project_id:
        folder = folder_picker.inside_home(project_id) if os.path.isdir(project_id) else None
        if folder is not None:
            return folder, Path(folder).name or '本地任务'
        res = query_app_server([('project/read', {'projectId': project_id})], experimental=True)[0]
        if 'error' not in res:
            proj = res.get('project') or res
            roots = proj.get('roots') or []
            root = next((x.get('path') for x in roots if isinstance(x, dict) and isinstance(x.get('path'), str)), None)
            if root and os.path.isdir(root):
                return root, proj.get('name') or Path(root).name or '本地任务'
    raise ValueError('请选择有效的项目或工作区文件夹')


def _build_async_review_fix_prompt(alert):
    """Build a concise rework prompt from an async code review alert's P0/P1 findings."""
    meta = (alert.get('meta') or {}) if isinstance(alert, dict) else {}
    try:
        from tatai.core import async_code_review
        builder = getattr(async_code_review, 'build_async_review_fix_prompt', None)
        if callable(builder):
            return builder(meta)
    except ImportError:
        pass
    findings = meta.get('findings') or []
    lines = ['请针对后台异步代码审查发现的高危 P0/P1 缺陷进行排查并修复，完成后运行定向测试验证：']
    for idx, item in enumerate(findings, 1):
        if isinstance(item, dict):
            sev = str(item.get('severity') or 'P1').strip()
            loc = str(item.get('file') or item.get('location') or '').strip()
            title = str(item.get('title') or item.get('summary') or item.get('issue') or item.get('reason') or '').strip()
            detail = str(item.get('reason') or item.get('detail') or item.get('description') or item.get('fix_hint') or '').strip()
            head = f'[{sev}] {loc}'.strip()
            body = '：'.join(part for part in (title, detail) if part)
            text = f'{head} {body}'.strip() if body else head
        else:
            text = str(item or '').strip()
        if text:
            lines.append(f'{idx}. {text}')
    if len(lines) == 1:
        summary = str(meta.get('summary') or (alert.get('text') if isinstance(alert, dict) else '') or '').strip()
        if summary:
            lines.append(f'1. {summary}')
    return '\n'.join(lines)


def _capture_accepted_snapshot(server, session_id, *, note=''):
    """Resolve active checkout cwd and capture a git tree snapshot outside `server.lock`."""
    capture_fn = getattr(team_orchestrator, 'capture_accepted_tree_snapshot', None)
    if not callable(capture_fn):
        return None
    try:
        from tatai.web.handlers.worktree import bound_worktree
        checkout = bound_worktree(server, session_id)
    except Exception:
        checkout = None
    cwd = None
    if isinstance(checkout, dict) and checkout.get('managed_by_tower') and checkout.get('worktree_path'):
        cwd = str(checkout['worktree_path'])
    if not cwd:
        with server.lock:
            task = server.sessions.get(session_id)
            cwd = task.get('cwd') if isinstance(task, dict) else None
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    try:
        params = inspect.signature(capture_fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs = {}
        if 'note' in params or has_var_kw:
            kwargs['note'] = note
        elif 'accept_note' in params:
            kwargs['accept_note'] = note
        snap = capture_fn(server, session_id, cwd, **kwargs)
        return snap if isinstance(snap, dict) and snap else None
    except Exception:
        return None


def _build_legacy_ledger_spans(session_id):
    """Build read-only fallback timeline spans from historical team_ledger role replies."""
    entries = teams.list_ledger_entries(session_id)
    replies = [e for e in entries if isinstance(e, dict) and e.get('entry_kind') == 'role_reply']
    if not replies:
        return []

    raw_items = []
    for idx, entry in enumerate(replies):
        meta = entry.get('meta') if isinstance(entry.get('meta'), dict) else {}
        tm = meta.get('turn_metrics') if isinstance(meta.get('turn_metrics'), dict) else {}
        usage = tm.get('usage') if isinstance(tm.get('usage'), dict) else {}
        try:
            duration_ms = max(0, int(tm.get('duration_ms') or 0))
        except (TypeError, ValueError):
            duration_ms = 0
        try:
            finished_at = float(entry.get('created_at') or 0.0)
        except (TypeError, ValueError):
            finished_at = 0.0
        started_at = max(0.0, finished_at - (duration_ms / 1000.0)) if (finished_at > 0.0 and duration_ms > 0) else finished_at
        try:
            input_tokens = max(0, int(tm.get('input_tokens') or usage.get('input_tokens') or 0))
        except (TypeError, ValueError):
            input_tokens = 0
        try:
            cached_tokens = max(0, int(
                tm.get('cached_input_tokens')
                or usage.get('cached_input_tokens')
                or usage.get('cache_read_input_tokens')
                or 0
            ))
        except (TypeError, ValueError):
            cached_tokens = 0
        try:
            output_tokens = max(0, int(tm.get('output_tokens') or usage.get('output_tokens') or 0))
        except (TypeError, ValueError):
            output_tokens = 0
        raw_items.append((idx, entry, meta, started_at, finished_at, duration_ms,
                          input_tokens, cached_tokens, output_tokens))

    timed_starts = [item[3] for item in raw_items if item[3] > 0.0]
    origin = min(timed_starts) if timed_starts else 0.0
    spans = []
    for idx, entry, meta, started_at, finished_at, duration_ms, in_tok, cached_tok, out_tok in raw_items:
        offset_ms = max(0, int(round((started_at - origin) * 1000.0))) if (started_at > 0.0 and origin > 0.0) else 0
        ratio = round(min(cached_tok, in_tok) / in_tok, 4) if (in_tok > 0 and cached_tok > 0) else 0.0
        text = str(entry.get('text') or '').strip()
        summary = (text[:237] + '...') if len(text) > 240 else text
        step_status = str(meta.get('step_status') or '').strip().lower()
        status = 'failed' if (step_status in {'failed', 'blocked'} or meta.get('worker_error')) else 'completed'
        spans.append({
            'node_id': f"ledger_{entry.get('seq', idx)}",
            'seq': entry.get('seq'),
            'role_id': str(entry.get('role_id') or ''),
            'role_name': str(meta.get('role_name') or ''),
            'task_kind': str(meta.get('task_kind') or meta.get('phase_label') or ''),
            'status': status,
            'started_at': started_at,
            'finished_at': finished_at,
            'offset_ms': offset_ms,
            'duration_ms': duration_ms,
            'input_tokens': in_tok,
            'cached_input_tokens': cached_tok,
            'output_tokens': out_tok,
            'cache_hit_ratio': ratio,
            'model': str(meta.get('model') or ''),
            'host': str(meta.get('host') or ''),
            'control_channel': str(meta.get('control_channel') or ''),
            'verdict': str(meta.get('verdict') or ''),
            'summary': summary,
            'source': 'legacy_ledger',
        })
    return spans


def _pin_explicit_entry(raw, previous=None):
    """A changed manual entry wins; explicit pin/reset choices remain authoritative."""
    if not isinstance(raw, dict) or 'entry_role_pinned' in raw or 'entry_role' not in raw:
        return raw
    result = dict(raw)
    old_entry = (previous or {}).get('entry_role')
    if raw['entry_role'] and raw['entry_role'] != old_entry:
        result['entry_role_pinned'] = True
    elif not raw['entry_role']:
        result['entry_role_pinned'] = False
    elif previous and 'entry_role_pinned' in previous:
        result['entry_role_pinned'] = previous['entry_role_pinned']
    return result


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
            if isinstance(payload, dict) and isinstance(payload.get('presets'), list):
                previous = {p['id']: p for p in teams.load_catalog().get('presets', [])}
                payload = dict(payload, presets=[
                    _pin_explicit_entry(p, previous.get(p.get('id'))) if isinstance(p, dict) else p
                    for p in payload['presets']])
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

    def handle_create_team_session(self, payload, *, launch=None):
        from tatai.core.board import remove_session_row
        from tatai.web.routes import _notify_board_changed, _with_session_summary

        from tatai.web.handlers.followups import classify_handler_input, record_verified_input
        classification = classify_handler_input(self, payload, scheduled=_scheduled_launch.get())
        respond = launch.respond if launch else self.send_json
        try:
            prompt = (payload.get('prompt') or '').strip()
            images = launch.images(payload) if launch else draft_images(payload.get('draftId'), payload.get('image_ids'))
            if not prompt and not images:
                raise ValueError('请输入任务内容或添加图片')
            if len(prompt) > MAX_PROMPT_CHARS:
                raise ValueError(f'任务内容不能超过 {MAX_PROMPT_CHARS} 字')
            raw_team = payload.get('team')
            if not isinstance(raw_team, dict):
                catalog = teams.load_catalog()
                presets = catalog.get('presets') or []
                from tatai.web.handlers.sessions import load_ui_preferences
                preset_id = payload.get('presetId') or load_ui_preferences(self.server).get('last_team_preset_id')
                chosen = next((p for p in presets if p['id'] == preset_id), None) or (presets[0] if presets else None)
                if not chosen:
                    raise ValueError('请先配置至少一个协同编队')
                raw_team = chosen
            else:
                baseline = next((p for p in teams.load_catalog().get('presets', [])
                    if p['id'] == raw_team.get('id')), None)
                raw_team = _pin_explicit_entry(raw_team, baseline)
            team_cfg = teams.validate_team_config(raw_team)
            teams.validate_company_session_config(team_cfg)
            root, project_name = _resolve_team_workspace_root(payload)
            topic_patch = extract_launch_topic_patch(payload)
        except PermissionError:
            respond(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, OSError) as exc:
            respond(400, {'error': str(exc)[:300]})
            return

        try:
            resolved_refs = resolve_launch_references(self, payload, prompt, launch)
        except SessionRefError as exc:
            respond(exc.status, {'error': exc.message})
            return
        uses_claude = any(r['host'] == 'claude' for r in team_cfg['roles'])
        lead_host = team_cfg['roles'][0]['host']
        title = (prompt or '查看图片').splitlines()[0][:120]
        requires_trust = uses_claude and root and not claude_launch.is_trusted(root)
        if launch:
            payload['team'] = team_cfg
            root = launch.prepare(
                root, 'team', title, uses_claude=uses_claude, provider=lead_host,
                can_launch_main=True,
            )
            if root is None:
                return
            requires_trust = requires_trust and launch.record is None
        if requires_trust:
            try:
                trusted = claude_launch.auto_trust_folder(root)
            except (OSError, ValueError) as exc:
                respond(503, {'error': f'写入 Claude 目录信任失败：{exc}'})
                return
            if not trusted:
                respond(400, {'error': '编队中包含 Claude 角色，只能在个人目录下的项目中运行'})
                return

        session_id = launch.reservation_id if launch else str(uuid.uuid4())
        now = time.time()
        adopted_paths = adopt_draft_images(images, session_id)
        image_ids = [p.name for p in adopted_paths]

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
        if topic_patch:
            try:
                set_session_topic(self.server, session_id, topic_patch, require_existing=False)
            except (OSError, ValueError):
                pass
        try:
            self.server.save_created_threads()
        except OSError:
            persist_observed(self.server)

        try:
            context_block, references = build_referenced_sessions_context(self.server, resolved_refs)
            teams.enable_team_session(session_id, team_cfg, virtual_root=True)
            request_id = payload.get('client_request_id') or str(uuid.uuid4())
            hook_protocol.register_dispatch_intent(
                self.server, session_id=session_id, request_id=request_id, raw_text=prompt,
                delivered_prompt=append_referenced_sessions_prompt(prompt, context_block),
                input_kind=classification.input_kind, source=classification.source, provider='team',
            )
            team_orchestrator.start_team_turn(
                self.server,
                session_id,
                prompt=append_referenced_sessions_prompt(prompt, context_block),
                display_text=prompt,
                user_meta={'referenced_sessions': references} if references else None,
                image_paths=adopted_paths,
                image_ids=image_ids,
                request_id=request_id,
                output_carrier=payload.get('output_carrier'),
            )
        except Exception as exc:
            with self.server.lock:
                remove_session_row(self.server.sessions, session_id, reason='team_create_failed_rollback', source='web.handlers.teams.handle_create_team_session')
                self.server.followups.pop(session_id, None)
                mark_deleted = getattr(self.server, 'mark_observed_deleted', None)
                if callable(mark_deleted):
                    mark_deleted(session_id)
            try:
                self.server.save_created_threads()
            except OSError:
                persist_observed(self.server)
            _notify_board_changed(self.server)
            respond(503, {'error': f'启动协同编队失败：{str(exc)[:300]}'})
            return

        record_verified_input(self.server, classification, session_id, prompt,
                              dedupe_key=f'thread:{session_id}')
        set_session_dispatch_source(self.server, session_id, payload.get('_resolved_dispatch_source'))
        _notify_board_changed(self.server)
        body = {
            'threadId': session_id,
            'hostId': 'team',
            'pending': False,
            'team': teams.public_session_info(session_id),
        }
        if payload.get('_resolved_dispatch_source'):
            body['dispatch_source'] = enrich_dispatch_source(self.server, payload['_resolved_dispatch_source'])
        respond(201, body if launch else _with_session_summary(self, body))

    def handle_get_session_team(self, session_id):
        with self.server.lock:
            exists = session_id in self.server.sessions
        info = teams.get_team_session(session_id)
        if not exists and info is None and not teams.has_team_history(session_id):
            self.send_json(404, {'error': '会话不存在'})
            return
        full_team = teams.serialize_team_session(info)
        resume_cfg = info['config'] if info and full_team is None else None
        self.send_json(200, {
            'ok': True,
            'session_id': session_id,
            'team': full_team,
            'team_resume_config': resume_cfg,
            'has_team_resume_config': bool(resume_cfg),
        })

    def handle_get_session_team_trace(self, session_id):
        from tatai.core.orchestration import context_store, trace
        from tatai.core.orchestration.store import OrchestrationStore

        principal = getattr(self, '_principal', None)
        if principal is not None and getattr(principal, 'kind', '') == 'share_guest':
            self.send_json(403, {'ok': False, 'error': 'forbidden'})
            return

        with self.server.lock:
            exists = session_id in self.server.sessions
        info = teams.get_team_session(session_id)
        if not exists and info is None and not teams.has_team_history(session_id):
            self.send_json(404, {'ok': False, 'error': '会话不存在'})
            return

        qs = parse_qs(urlsplit(getattr(self, 'path', '') or '').query)
        handoff_id = (qs.get('handoff_id') or [''])[0].strip()
        raw_max_runs = (qs.get('max_runs') or [''])[0].strip()
        max_runs = 10
        if raw_max_runs:
            try:
                max_runs = int(raw_max_runs)
            except ValueError:
                self.send_json(400, {'ok': False, 'error': 'invalid_max_runs'})
                return
            if max_runs < 1:
                self.send_json(400, {'ok': False, 'error': 'invalid_max_runs'})
                return
            max_runs = min(max_runs, 50)

        db_path = Path(paths.DATA_DIR) / 'orchestration.sqlite3'
        if handoff_id:
            if not db_path.is_file():
                self.send_json(404, {'ok': False, 'error': 'handoff_not_found'})
                return
            try:
                with closing(OrchestrationStore(db_path)) as store:
                    handoff = trace.get_session_handoff(store, session_id, handoff_id)
            except PermissionError:
                self.send_json(403, {'ok': False, 'error': 'forbidden'})
                return
            except (KeyError, FileNotFoundError):
                self.send_json(404, {'ok': False, 'error': 'handoff_not_found'})
                return
            except ValueError:
                self.send_json(400, {'ok': False, 'error': 'invalid_handoff_id'})
                return
            self.send_json(200, {'ok': True, 'session_id': session_id, 'handoff': handoff})
            return

        if db_path.is_file():
            try:
                with closing(OrchestrationStore(db_path)) as store:
                    trace_data = trace.build_session_trace(store, session_id, max_runs=max_runs)
            except ValueError as exc:
                self.send_json(400, {'ok': False, 'error': str(exc)[:200]})
                return
        else:
            trace_data = {
                'root_session_id': session_id,
                'runs': [],
                'blackboard': {
                    'version': 0,
                    'updated_by': '',
                    'updated_at': 0.0,
                    'fields': {key: [] for key in context_store.BLACKBOARD_KEYS},
                },
                'handoffs': [],
            }

        if trace_data['runs']:
            legacy_spans = []
            source = 'orchestration'
        else:
            legacy_spans = _build_legacy_ledger_spans(session_id)
            source = 'legacy_ledger' if legacy_spans else 'orchestration'

        self.send_json(200, {
            'ok': True,
            'session_id': session_id,
            'source': source,
            'runs': trace_data['runs'],
            'legacy_spans': legacy_spans,
            'blackboard': trace_data['blackboard'],
            'handoffs': trace_data['handoffs'],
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
                raw_team = payload.get('team')
                if not isinstance(raw_team, dict):
                    raise ValueError('请选择或配置协同编队')
                previous = teams.get_team_session(session_id) or {}
                baseline = previous.get('config') or next((p for p in teams.load_catalog().get('presets', [])
                    if p['id'] == raw_team.get('id')), None)
                raw_team = _pin_explicit_entry(raw_team, baseline)
                team_cfg = teams.validate_team_config(raw_team)
                teams.validate_company_session_config(team_cfg)
                cwd = task.get('cwd') or ''
                if any(r['host'] == 'claude' for r in team_cfg['roles']) and cwd and not claude_launch.is_trusted(cwd):
                    if not claude_launch.auto_trust_folder(cwd):
                        self.send_json(400, {'error': '编队中包含 Claude 角色，只能在个人目录下的项目中运行'})
                        return
                already_team = teams.is_team_session(session_id)
                if already_team:
                    info = teams.update_team_session_config(session_id, raw_team)
                else:
                    previous = teams.get_team_session(session_id)
                    target_sid = teams.resolve_single_model_target(session_id) or session_id
                    with self.server.lock:
                        if session_busy(self.server, target_sid):
                            raise RuntimeError('请等待当前单模型轮次执行完毕后再开启多 Agent 协作')
                    if teams.has_team_history(session_id):
                        delta = team_orchestrator.read_single_model_delta(self.server, session_id, info=previous)
                        baseline, delta_messages = None, delta.get('messages')
                    else:
                        baseline = read_raw_host_transcript(self.server, session_id).get('messages')
                        delta_messages = None
                    with self.server.lock:
                        if session_busy(self.server, target_sid):
                            raise RuntimeError('请等待当前单模型轮次执行完毕后再开启多 Agent 协作')
                        _, single_view = single_model_task_view(self.server, self.server.sessions[session_id])
                        info = teams.enable_team_session(
                            session_id,
                            team_cfg,
                            baseline_messages=baseline,
                            delta_messages=delta_messages,
                            bind_role_id=payload.get('bind_role_id'),
                            bind_worker_sid=None if task.get('is_team_root') else session_id,
                            bind_provider=task.get('provider'),
                            bind_native_id=task.get('native_session_id') or session_id,
                            virtual_root=bool(task.get('is_team_root')),
                        )
                        if target_sid != session_id:
                            self.server.sessions[session_id].update(
                                updated_at=single_view['updated_at'],
                                last_activity_at=single_view['last_activity_at'],
                                app_unread=bool(single_view.get('app_unread')),
                            )
                followup_prompt = (payload.get('prompt') or '').strip()
                if followup_prompt:
                    team_orchestrator.start_team_turn(
                        self.server, session_id, prompt=followup_prompt,
                        output_carrier=payload.get('output_carrier'),
                    )
                self.server.bump_event_seq()
                self.send_json(200, {'ok': True, 'team': info})
                return

            if action == 'update':
                if not teams.is_team_session(session_id):
                    self.send_json(400, {'error': '当前会话尚未开启多 Agent 协作'})
                    return
                raw_team = payload.get('team') or {}
                previous = teams.get_team_session(session_id) or {}
                raw_team = _pin_explicit_entry(raw_team, previous.get('config'))
                teams.validate_company_session_config(teams.validate_team_config(raw_team))
                info = teams.update_team_session_config(session_id, raw_team)
                self.server.bump_event_seq()
                self.send_json(200, {'ok': True, 'team': info})
                return

            if action in {'gate_accept', 'gate_rework'}:
                self.handle_team_gate_ruling(session_id, action, payload)
                return

            if action in {'async_review_dismiss', 'async_review_fix'}:
                self.handle_async_review_action(session_id, action, payload)
                return

            if action in {'acceptance_add', 'acceptance_waive', 'acceptance_reopen', 'acceptance_delete'}:
                if not teams.is_team_session(session_id):
                    self.send_json(404, {'error': '当前会话尚未开启多 Agent 协作'})
                    return
                if action == 'acceptance_add':
                    item_text = payload.get('text')
                    if not isinstance(item_text, str) or not item_text.strip():
                        raise ValueError('请输入验收要求')
                    item_spec = {'text': item_text, 'required': payload.get('required')}
                    if 'requires_human' in payload and payload.get('requires_human') is not None:
                        if not isinstance(payload.get('requires_human'), bool):
                            raise ValueError('无效的人工前置标识')
                        item_spec['requires_human'] = payload.get('requires_human')
                    teams.upsert_acceptance_items(
                        session_id, [item_spec],
                        source='user', updated_by='user',
                    )
                else:
                    key = payload.get('item_key')
                    if not isinstance(key, str) or not key:
                        raise ValueError('缺少验收项标识')
                    if action == 'acceptance_waive':
                        reason = payload.get('reason', '')
                        if not isinstance(reason, str):
                            raise ValueError('无效的豁免原因')
                        changed = teams.waive_acceptance_item(session_id, key, reason)
                    elif action == 'acceptance_reopen':
                        changed = teams.reopen_acceptance_item(session_id, key)
                    else:
                        changed = teams.delete_acceptance_item(session_id, key)
                    if not changed:
                        self.send_json(404, {'error': '验收项不存在'})
                        return
                self.server.bump_event_seq()
                self.send_json(200, {'ok': True, 'team': teams.public_session_info(session_id),
                                     'goal_ledger': goal_ledger.serialize_public_ledger(session_id)})
                return

            if action == 'continue_checkpoint':
                bypass_stage_budget = payload.get('bypass_stage_budget', False)
                if not isinstance(bypass_stage_budget, bool):
                    self.send_json(400, {'error': 'bypass_stage_budget 必须为布尔值'})
                    return
                if not teams.is_team_session(session_id):
                    self.send_json(400, {'error': '当前会话未处于阶段确认状态'})
                    return
                note = (payload.get('note') or '').strip()
                harness_override = str(payload.get('harness_override') or '').strip().lower()
                if harness_override not in {'', 'cli', 'app'}:
                    self.send_json(400, {'error': '无效的通道覆盖选项'})
                    return
                tinfo = teams.get_team_session(session_id) or {}
                tstate = tinfo.get('state') or {}
                cp = (tstate.get('checkpoint') or {}) if tstate.get('status') == 'paused_checkpoint' else {}
                checkpoint_id = payload.get('checkpoint_id')
                if checkpoint_id is not None and (not isinstance(checkpoint_id, str) or checkpoint_id != cp.get('checkpoint_id')):
                    raise team_orchestrator.TeamBusyError('该暂停检查点已变化，请刷新会话状态')
                if harness_override != 'cli' and cp.get('kind') == 'harness_unavailable':
                    host = cp.get('blocked_host')
                    if host in team_orchestrator.NATIVE_HARNESS_HOSTS:
                        ready, status, detail = team_orchestrator.check_native_harness_ready(self.server, host)
                        sidecar_missing = team_orchestrator.checkpoint_sidecar_missing(session_id, cp, detail)
                        if not ready or sidecar_missing:
                            if sidecar_missing:
                                reason = (
                                    'Sidecar 已连接，但当前桌面端版本不支持续写切模型，请升级桌面端'
                                    if detail.get('sidecar') else
                                    'Sidecar 未连接，此派单需要通过 Antigravity 桌面桥接指定模型，请开启或重连'
                                    f'「{identity.ANTIGRAVITY_SIDECAR_TITLE}」后再重试'
                                )
                            elif host == 'codex':
                                reason = (
                                    f'仍未检测到本机 Codex App 原生中继连接（状态：{status}）。'
                                    '若 Codex 桌面端刚打开或重启，请先在 Codex App 内点开或发送任意一条会话以激活插件后再重试'
                                )
                            else:
                                reason = (
                                    '仍未检测到 Antigravity 桌面桥接连接，请确认 Antigravity 桌面端已打开'
                                    f'并启用「{identity.ANTIGRAVITY_SIDECAR_TITLE}」后再重试'
                                )
                            can_cli_hint = '，或点击「本轮改用命令行通道继续」' if cp.get('can_fallback_cli') else ''
                            self.send_json(409, {'error': reason + can_cli_hint + '。'})
                            return
                        harness_override = 'app'
                req_id = team_orchestrator.start_team_turn(
                    self.server,
                    session_id,
                    prompt=note,
                    resume_checkpoint=True,
                    expected_checkpoint_id=cp.get('checkpoint_id'),
                    harness_override=harness_override or None,
                    bypass_stage_budget=bypass_stage_budget,
                    output_carrier=payload.get('output_carrier'),
                )
                self.send_json(202, {'ok': True, 'client_request_id': req_id, 'team': teams.public_session_info(session_id)})
                return

            if action == 'dismiss_checkpoint':
                checkpoint_id = payload.get('checkpoint_id')
                if checkpoint_id is not None and not isinstance(checkpoint_id, str):
                    raise ValueError('无效的检查点标识')
                team_info = team_orchestrator.dismiss_design_checkpoint(
                    self.server,
                    session_id,
                    checkpoint_id=checkpoint_id,
                )
                self.send_json(200, {'ok': True, 'team': team_info})
                return

            if action == 'disable':
                current = teams.get_team_session(session_id)
                if not current or current['state'].get('enabled', True) is not True:
                    self.send_json(400, {'error': '当前会话未处于多 Agent 协作模式'})
                    return
                if team_orchestrator.is_team_run_active(session_id):
                    self.send_json(409, {'error': '请先停止当前正在运行的协同任务，再退出多 Agent 模式'})
                    return
                target_sid = teams.coordinator_worker_sid(current) or session_id
                native = read_raw_host_transcript(self.server, target_sid) if target_sid != session_id or not (
                    task.get('is_team_root') or current['state'].get('virtual_root')
                ) else {}
                with self.server.lock:
                    if team_orchestrator.is_team_run_active(session_id) or current['state'].get('status') == 'running':
                        raise RuntimeError('请先停止当前正在运行的协同任务，再退出多 Agent 模式')
                    if not teams.disable_team_session(session_id, baseline_count=len(native.get('messages') or [])):
                        raise RuntimeError('当前会话模式已变化，请刷新后重试')
                    cur_t = self.server.sessions.get(session_id)
                    if cur_t:
                        cur_t['updated_at'] = time.time()
                    if (self.server.followups.get(session_id) or {}).get('team_turn'):
                        self.server.followups.pop(session_id, None)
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
                    output_carrier=payload.get('output_carrier'),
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

    def handle_team_gate_ruling(self, session_id, action, payload):
        note_limit = 500 if action == 'gate_accept' else 2000
        note = payload.get('note', '')
        gate_round = payload.get('gate_round')
        if not isinstance(note, str) or len(note) > note_limit:
            raise ValueError(f'备注须为不超过 {note_limit} 字的文本')
        if gate_round is not None and (type(gate_round) is not int or gate_round <= 0):
            raise ValueError('终验轮次须为正整数')

        verified_snapshot = (
            _capture_accepted_snapshot(self.server, session_id, note=note)
            if action == 'gate_accept' else None
        )

        # Serialize rulings with the orchestrator's turn reservation on the same board.
        with self.server.lock:
            if not teams.is_team_session(session_id):
                self.send_json(404, {'error': '当前会话尚未开启多 Agent 协作'})
                return
            if team_orchestrator.is_team_run_active(session_id):
                raise RuntimeError('当前协同任务正在运行，请等待结束后再裁决')
            if action == 'gate_accept':
                try:
                    info, changed = teams.accept_final_gate_fuse(
                        session_id,
                        note=note,
                        expected_round=gate_round,
                        verified_snapshot=verified_snapshot,
                    )
                except KeyError:
                    self.send_json(404, {'error': '会话不存在'})
                    return
                task = self.server.sessions.get(session_id)
                if task is not None:
                    if str(task.get('last_error') or '').startswith('终验门禁熔断，待人工裁决。'):
                        task.pop('last_error', None)
                    task['updated_at'] = time.time()
                self.server.bump_event_seq()
                status, result = 200, {'accepted': changed, 'team': info}
            else:
                state = (teams.get_team_session(session_id) or {}).get('state') or {}
                gate = state.get('final_gate_state') or {}
                if state.get('status') == 'running':
                    raise RuntimeError('当前协同任务正在运行，请等待结束后再裁决')
                if gate.get('status') != 'fuse_warning':
                    raise RuntimeError('当前会话不处于终验门禁待裁决状态')
                if gate_round is not None and gate_round != gate.get('round'):
                    raise RuntimeError('终验状态已变化，请刷新后重试')
                rework_prompt = teams.build_gate_rework_prompt(gate, note=note)
                system_trigger = turn_triggers.build_gate_rework_trigger(gate, prompt=rework_prompt, note=note)
                req_id = team_orchestrator.start_team_turn(
                    self.server, session_id,
                    prompt=rework_prompt,
                    record_user_entry=True,
                    user_meta={'gate_rework': True, 'from_gate_round': gate.get('round'),
                               **({'user_note': note.strip()} if note.strip() else {})},
                    system_trigger=system_trigger,
                )
                status, result = 202, {'client_request_id': req_id, 'team': teams.public_session_info(session_id)}
        self.send_json(status, {'ok': True, **result})

    def handle_async_review_action(self, session_id, action, payload):
        alert_id = payload.get('alert_id')
        if not isinstance(alert_id, str) or not alert_id.strip() or len(alert_id) > 128:
            raise ValueError('缺少审查提醒标识')
        alert_id = alert_id.strip()

        if action == 'async_review_dismiss':
            if not teams.is_team_session(session_id):
                self.send_json(404, {'error': '当前会话尚未开启多 Agent 协作'})
                return
            info, changed = teams.resolve_async_review_alert(session_id, alert_id, status='dismissed')
            if info is None:
                self.send_json(404, {'error': '会话不存在'})
                return
            self.server.bump_event_seq()
            self.send_json(200, {'ok': True, 'dismissed': changed, 'team': info})
            return

        with self.server.lock:
            if not teams.is_team_session(session_id):
                self.send_json(404, {'error': '当前会话尚未开启多 Agent 协作'})
                return
            state = (teams.get_team_session(session_id) or {}).get('state') or {}
            if team_orchestrator.is_team_run_active(session_id) or state.get('status') == 'running':
                raise RuntimeError('当前协同任务正在运行，请等待结束后再派发修复')
            alert = teams.get_async_review_alert(session_id, alert_id)
            if not alert:
                self.send_json(404, {'error': '未找到对应的后台审查提醒'})
                return
            if (alert.get('meta') or {}).get('status') == 'fix_dispatched':
                raise RuntimeError('该高危审查提醒已派发修复')
            fix_prompt = _build_async_review_fix_prompt(alert)
            system_trigger = turn_triggers.build_async_review_fix_trigger(alert.get('meta') or alert, prompt=fix_prompt)
            req_id = team_orchestrator.start_team_turn(
                self.server,
                session_id,
                prompt=fix_prompt,
                record_user_entry=True,
                user_meta={'async_review_fix': True, 'alert_id': alert_id},
                system_trigger=system_trigger,
            )
            teams.resolve_async_review_alert(session_id, alert_id, status='fix_dispatched')
            self.server.bump_event_seq()
            info = teams.public_session_info(session_id)
        self.send_json(202, {'ok': True, 'client_request_id': req_id, 'team': info})
