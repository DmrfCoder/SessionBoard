"""HTTP handlers for Codex: creating tasks through the App Server and receiving the Codex plugin's hooks.

_is_app_bridge lives here, beside handle_create_thread, because both look up AppServerBridge in the
same module (as they did in server.py); tests replace it there (plan section 3.3)."""
import json
import os
from pathlib import Path
import re
import threading
import time

from app_server_bridge import (
    AppServerBridge,
    BridgeError,
    query_app_server,
    start_named_thread,
    wait_for_bridge_thread_ready,
    resolve_codex_profile,
)
import cli_continuations
import folder_picker

from tatai.core import hook_bridge, team_orchestrator, worktree
from tatai.core.dispatch_provenance import resolve_thread_dispatch, strip_internal_dispatch_fields, set_session_dispatch_source, enrich_dispatch_source
from tatai import paths
from tatai.core.dispatch import dispatch_ready_cli_followups, wake_worktree_waiters
from tatai.core.followup_state import _clear_settled_followup, pending_cli_followups
from tatai.core.ids import SESSION_ID_RE
from tatai.core.observed import persist_observed
from tatai.core import hook_protocol
from tatai.core.permissions import _scheduled_launch
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.runner_identity import validate_hook_runner_claims
from tatai.core.prompts import (
    append_referenced_sessions_prompt,
    clean_automatic_title,
    image_prompt,
    normalize_output_carrier,
    should_append_board_guidance,
    with_reply_style,
    with_visual_guidance,
)
from tatai.core.session_refs import SessionRefError, build_referenced_sessions_context, resolve_launch_references
from tatai.core.uploads import adopt_draft_images, draft_images
from tatai.core.workspace import chat_folder
from tatai.hosts.codex.app import CODEX_SUGGESTION_HEADER, codex_task
from tatai.hosts.codex.projects import codex_project_for
from tatai.hosts.origins import apply_session_origin
import tatai.paths  # for functions whose own local variable is called `paths`
from tatai.web.handlers import worktree as worktree_handlers
from tatai.web.handlers.worktree import (
    WorktreeLaunch, WorktreeRequestError, check_worktree_deploy_guard, main_readonly_prompt,
    observe_main_deploy_hook, worktree_deploy_prompt,
)
from tatai.web.handlers.sessions import extract_launch_topic_patch, set_session_topic
from tatai.web.limits import MAX_PROMPT_BODY, MAX_PROMPT_CHARS


def _is_app_bridge(obj):
    if obj is None:
        return False
    cls = AppServerBridge
    return isinstance(obj, cls) if isinstance(cls, type) else callable(getattr(obj, 'pending_questions', None))


class CodexHandlers:
    """Codex: new tasks through the App Server, and the hooks of the Codex plugin."""

    def handle_create_thread(self):
        try:
            payload = self.read_browser_json(MAX_PROMPT_BODY)
            if not isinstance(payload, dict):
                raise ValueError('payload')
            strip_internal_dispatch_fields(payload)
            resolve_thread_dispatch(self, payload)
            mode = payload.get('worktree_mode', 'direct')
            if mode not in ('direct', 'worktree', 'wait_main', 'auto'):
                raise ValueError('worktree_mode')
            extract_launch_topic_patch(payload)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, AttributeError):
            self.send_json(400, {'error': '无效的项目或任务内容'})
            return
        if mode != 'direct' or payload.get('worktree_remember_pref') not in (None, False):
            self.send_json(*WorktreeLaunch(self.server, payload).run(self))
        else:
            self.launch_thread(payload)

    def launch_thread(self, payload, *, launch=None):
        from tatai.web.routes import _notify_board_changed, _with_session_summary

        from tatai.web.handlers.followups import classify_handler_input, record_verified_input
        classification = classify_handler_input(self, payload, scheduled=_scheduled_launch.get())
        respond = launch.respond if launch else self.send_json
        readonly_request = bool(launch and payload.get('worktree_mode') == 'readonly_main')
        folder_root = None
        try:
            if payload.get('_dispatch_resolved') is not True:
                resolve_thread_dispatch(self, payload)
            topic_patch = extract_launch_topic_patch(payload)
            host = payload.get('host')
            launch_options = {'launch': launch} if launch else {}
            if host == 'claude':
                self.handle_create_claude_session(payload, **launch_options)
                return
            if host == 'antigravity':
                self.handle_create_antigravity_session(payload, **launch_options)
                return
            if host == 'team':
                self.handle_create_team_session(payload, **launch_options)
                return
            if launch and host == 'trae':
                respond(400, {'ok': False, 'error': 'TRAE 仅支持观测在 IDE 中打开的 Worktree'})
                return
            if isinstance(payload, dict) and payload.get('folderPath') is not None:
                try:
                    folder = folder_picker.target_folder(payload.get('folderPath'), payload.get('newFolder'))
                    if readonly_request:
                        folder_root = folder
                    else:
                        payload['projectId'] = codex_project_for(folder)
                except (ValueError, OSError) as exc:
                    respond(400, {'error': str(exc)[:200]})
                    return
                except RuntimeError as exc:
                    respond(503, {'error': f'创建 Codex 项目失败：{str(exc)[:300]}'})
                    return
            if isinstance(payload, dict) and payload.get('chat') is True:
                # A Codex thread without a project writes its rollout only at its first turn, which the
                # separate bridge process cannot resume; a "纯聊天" project on the board's folder can.
                try:
                    payload['projectId'] = codex_project_for(chat_folder())
                except RuntimeError as exc:
                    respond(503, {'error': f'创建 Codex 项目失败：{str(exc)[:300]}'})
                    return
            project_id = payload.get('projectId')
            prompt = payload.get('prompt') or ''
            if not folder_root and (not isinstance(project_id, str) or not re.fullmatch('[0-9a-f-]{36}', project_id)):
                raise ValueError('projectId')
            if not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_CHARS:
                raise ValueError('prompt')
            prompt = prompt.strip()
            model = payload.get('model') or None
            effort = payload.get('effort') or None
            channel_options = {}
            for key in ('model_provider', 'codex_profile'):
                value = payload.get(key)
                if value not in (None, ''):
                    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', value):
                        raise ValueError(key)
                    channel_options[key] = value
            profile = resolve_codex_profile(channel_options.get('codex_profile')) if channel_options.get('codex_profile') else None
            if model is not None and not isinstance(model, str):
                raise ValueError('model')
            if effort is not None and not isinstance(effort, str):
                raise ValueError('effort')
            if isinstance(model, str):
                model = model.strip() or None
            if isinstance(effort, str):
                effort = effort.strip() or None
            images = launch.images(payload) if launch else draft_images(payload.get('draftId'), payload.get('image_ids'))
        except (WorktreeRequestError, worktree.WorktreeError):
            raise
        except PermissionError:
            respond(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            respond(400, {'error': '无效的项目或任务内容'})
            return
        try:
            resolved_refs = resolve_launch_references(self, payload, prompt, launch)
        except SessionRefError as exc:
            respond(exc.status, {'error': exc.message})
            return
        if (model or effort) and not channel_options and not (model and '/' in model):
            try:
                catalog = {item['id']: item for item in self.server.available_models()}
            except Exception as exc:
                respond(503, {'error': f'暂时无法读取可用模型：{exc}'})
                return
            if model:
                selected = catalog.get(model)
                if not selected:
                    respond(400, {'error': '所选模型当前不可用'})
                    return
                if not effort:
                    effort = selected.get('default_effort')
                if effort and effort not in selected.get('efforts', []):
                    respond(400, {'error': '该模型不支持所选思考深度'})
                    return
            else:
                supported_efforts = {e for item in catalog.values() for e in (item.get('efforts') or [])}
                if not supported_efforts or effort not in supported_efforts:
                    respond(400, {'error': '所选思考深度当前不可用'})
                    return
        bridge = None
        try:
            project = {}
            root = folder_root
            if not root:
                project_result = query_app_server([('project/read', {'projectId': project_id})], experimental=True)[0]
                if 'error' in project_result:
                    respond(404, {'error': '项目不存在'})
                    return
                project = project_result.get('project') or project_result
                root = next((x.get('path') for x in project.get('roots') or ()
                             if isinstance(x, dict) and isinstance(x.get('path'), str)), None)
            if not root or not os.path.isdir(root):
                respond(409, {'error': '项目目录当前不可用'})
                return
            project_name = project.get('name') or Path(root).name
            if launch:
                title = prompt[:120] or ('查看图片' if images else '未命名任务')
                root = launch.prepare(root, 'codex', title)
                if root is None:
                    return
            readonly = bool(launch and launch.main_readonly)
            if folder_root:
                project_id = codex_project_for(root)
                project_name = Path(root).name
            context_block, _ = build_referenced_sessions_context(self.server, resolved_refs)
            start_params = {'projectId': project_id, 'cwd': root}
            if readonly:
                start_params.update(sandbox='read-only', approvalPolicy='never')
            if model:
                start_params['model'] = model
            if prompt or images or context_block or channel_options:
                # One app-server process creates the thread and runs its first turn.
                perms = board_permissions(self.server)
                approvals = board_approvals(self.server)
                codex_tier = perms.effective_tier_for('codex_cli')
                board_title = prompt[:120] or ('查看图片' if images else '未命名任务')
                bridge = AppServerBridge(
                    None,
                    '',
                    self.server.update_followup,
                    tatai.paths.DATA_DIR / 'companion.log',
                    model=model,
                    effort=effort,
                    start_params=start_params,
                    cwd=root,
                    permission_tier=codex_tier,
                    approval_store=approvals,
                    endpoint='codex_cli',
                    ticket_ttl=perms.ttl_for('codex_cli'),
                    workspace_roots=[root] if root else (),
                    thread_name=board_title,
                    **({'read_only': True} if readonly else {}),
                    **channel_options,
                )
                bridge.start()
                if not wait_for_bridge_thread_ready(bridge, startup_timeout=40) or bridge.start_error:
                    raise RuntimeError(bridge.start_error or 'Codex 创建任务超时')
                session_id = bridge.task_id
            else:
                # Name the empty thread so Codex persists it; later follow-ups can then find it.
                try:
                    session_id = start_named_thread(start_params, prompt[:120] or '未命名任务').get('id')
                except BridgeError as exc:
                    raise RuntimeError(str(exc)) from exc
            if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(f'{session_id}.jsonl'):
                raise RuntimeError('Codex 未返回有效任务 ID')
            if launch:
                launch.bind(session_id, prompt=prompt)
            now = time.time()
            output_carrier = normalize_output_carrier(payload.get('output_carrier'))
            paths = adopt_draft_images(images, session_id)
            question = append_referenced_sessions_prompt(image_prompt(prompt, paths), context_block)
            if question and should_append_board_guidance(output_carrier):
                question = with_visual_guidance(question, host='codex', model=model, output_carrier=output_carrier)
                question = with_reply_style(question, output_carrier=output_carrier)
            if question and launch:
                question = worktree_deploy_prompt(question, launch.record, board=self.server)
            if readonly and question:
                question = main_readonly_prompt(question)
            if prompt:
                hook_protocol.register_dispatch_intent(
                    self.server, session_id=session_id, request_id=payload.get('client_request_id'),
                    raw_text=prompt, delivered_prompt=question, provider='codex',
                    input_kind=classification.input_kind, source=classification.source,
                    has_images=bool(paths), preserve_classification=True,
                )
                record_verified_input(self.server, classification, session_id, prompt,
                                      dedupe_key=f'thread:{session_id}')
            session_row = {
                'session_id': session_id,
                'provider': 'codex',
                'title': prompt[:120] or ('查看图片' if paths else '未命名任务'),
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'status': 'running' if question else 'completed',
                'prompt_at': now,
                'project_name': project_name,
                'cwd': root,
                'last_event': 'board_created',
                'created_by_board': True,
                'observed_by_board': True,
                'status_pending': False,
                'origin': 'board',
                'endpoint': 'codex_cli',
                **({'main_readonly': True} if readonly else {}),
            }
            if model:
                session_row['model'] = model
            if effort:
                session_row['effort'] = effort
            session_row.update(channel_options)
            if profile:
                for key in ('model', 'effort'):
                    if not session_row.get(key) and profile.get('reasoning_effort' if key == 'effort' else key):
                        session_row[key] = profile['reasoning_effort' if key == 'effort' else key]
            with self.server.lock:
                self.server.sessions[session_id] = session_row
            set_session_dispatch_source(self.server, session_id, payload.get('_resolved_dispatch_source'))
            if topic_patch:
                try:
                    set_session_topic(self.server, session_id, topic_patch, require_existing=False)
                except (OSError, ValueError):
                    pass
            try:
                self.server.save_created_threads()
            except OSError:
                pass
            if bridge is not None:
                bridge.prompt = question
                followup_row = {'status': 'starting', 'error': None, 'approval': None, 'updated_at': now, 'submitted_at': now, 'bridge': bridge}
                if model:
                    followup_row['model'] = model
                if effort:
                    followup_row['effort'] = effort
                with self.server.lock:
                    self.server.followups[session_id] = followup_row
            _notify_board_changed(self.server)
            if bridge is not None:
                bridge.proceed.set()
            body = {'threadId': session_id, 'hostId': 'local'}
            if payload.get('_resolved_dispatch_source'):
                body['dispatch_source'] = enrich_dispatch_source(self.server, payload['_resolved_dispatch_source'])
            respond(201, body if launch else _with_session_summary(self, body))
        except (WorktreeRequestError, worktree.WorktreeError):
            raise
        except Exception as exc:
            if launch and bridge is not None:
                bridge.interrupt()
            import traceback
            traceback.print_exc()  # lands in server.log for diagnosis
            respond(503, {'error': f'创建任务失败：{str(exc)[:300]}'})

    def handle_board_hook(self):
        try:
            import board_hook_dispatch
            event = self.read_plugin_json()
            if event.get('provider') != 'trae':
                validate_hook_runner_claims(self.server, 'codex', event)
            output = board_hook_dispatch.dispatch(event, board=self.server)
            if event['hook_event_name'] == 'PreToolUse' and event.get('provider') != 'trae':
                sid = event['session_id']
                root = event.get('root_session_id') or cli_continuations.root_for_child(sid, 'codex') or sid
                denial = check_worktree_deploy_guard(
                    self.server, root, event.get('tool_name'), event.get('tool_input'), native_id=sid,
                )
                if denial:
                    self.send_json(200, {'output': {'hookSpecificOutput': {
                        'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                        'permissionDecisionReason': denial['reason'],
                    }}})
                    return
            policy = hook_bridge.request_policy(self.server, event)
            if (event.get('provider') != 'trae' and event['hook_event_name'] in {'PreToolUse', 'Stop'}
                    and (policy.get('block') or policy.get('stop_reason'))
                    and not any(event.get(flag) for flag in (
                        'subagent', 'agent_id', 'ephemeral', 'temporary', 'isolated_background',
                        'cli_runner', 'is_child_continuation', 'async_rewake',
                    )) and event.get('thread_source') != 'subagent'
                    and not (isinstance(event.get('source'), dict) and 'subagent' in event['source'])):
                sid = event['session_id']
                child_root = cli_continuations.root_for_child(sid, 'codex')
                if child_root is None:
                    root = event.get('root_board_sid') or event.get('root_session_id') or sid
                    with self.server.lock:
                        task = dict(self.server.sessions.get(root) or {})
                    if not any(task.get(flag) for flag in ('ephemeral', 'temporary', 'is_team_worker', 'cli_runner')):
                        tpath = event.get('transcript_path') or task.get('transcript_path') or task.get('path')
                        receipt = hook_protocol.extract_codex_verified_answer_from_transcript(
                            tpath, turn_id=event.get('turn_id'),
                        )
                        tracker = hook_protocol.desktop_question_tracker(self.server)
                        key = ('codex', root)
                        aliases = []
                        if receipt:
                            content_fp = hook_protocol.question_reply_content_fingerprint(
                                receipt['questions'], receipt['answers'],
                                turn_id=receipt['turn_id'] or event.get('turn_id'),
                            )
                            aliases = [(receipt['turn_id'], receipt['question_id']),
                                       ('content', content_fp) if content_fp else None]
                        if receipt and tracker.reserve_report_any(key, aliases) is not None:
                            try:
                                result = hook_bridge.notify_question_answered(
                                    self.server, root, dict(receipt, id=receipt['question_id']), receipt['answers'],
                                    provider='codex', delivery_channel='desktop_native', source='desktop_native',
                                    native_session_id=event.get('native_session_id') or sid,
                                    cwd=event.get('cwd'), transcript_path=tpath,
                                    is_child_continuation=False, cli_runner=False,
                                )
                                if not result.get('_question_answered_delivery_failed'):
                                    tracker.mark_reported_all(key, aliases)
                                    tracker.clear_pending(key)
                                    policy = hook_bridge.request_policy(self.server, event)
                                    if result.get('context'):
                                        policy = dict(policy)
                                        policy['context'] = '\n\n'.join(dict.fromkeys(
                                            value for value in (result['context'], policy.get('context')) if value
                                        ))
                            finally:
                                tracker.release_report_all(key, aliases)
            output = hook_bridge.merge_output(event, output, policy)
            if event['hook_event_name'] == 'PreToolUse' and event.get('provider') != 'trae':
                observe_main_deploy_hook(self.server, root, event, output)
            # Another host plugin may reject Stop. Only the host's actual
            # task_complete/turn_aborted stream (or our bridge) ends Codex work.
            if event['hook_event_name'] in {'UserPromptSubmit', 'Interrupt'}:
                self.record_plugin_activity(event)
            self.send_json(200, {'output': output})
        except PermissionError:
            self.send_error(403)
        except (ValueError, TypeError, KeyError) as exc:
            self.send_json(400, {'error': str(exc)[:500]})
        except Exception as exc:
            self.send_json(503, {'error': str(exc)[:500]})

    def record_plugin_activity(self, payload):
        from tatai.core.board import remove_session_row
        import hashlib
        (name, sid) = (payload['hook_event_name'], payload['session_id'])
        if payload.get('provider') != 'trae' and (
            payload.get('ephemeral') is True
            or ('transcript_path' in payload and not payload.get('transcript_path'))
        ):
            with self.server.lock:
                self.server.excluded_sessions.add(sid)
                existed = remove_session_row(self.server.sessions, sid, reason='codex_ephemeral_or_no_transcript_hook', source='web.handlers.codex.record_plugin_activity', excluded=True) is not None
                self.server.followups.pop(sid, None)
            if existed:
                persist_observed(self.server)
            return
        prompt = payload.get('prompt')
        if payload.get('provider') != 'trae':
            import observed_sessions as _obs
            with self.server.lock:
                existing_row = self.server.sessions.get(sid)
            if _obs.is_ignored_background_session(existing_row, title=prompt, prompt=prompt):
                with self.server.lock:
                    self.server.excluded_sessions.add(sid)
                    existed = remove_session_row(self.server.sessions, sid, reason='ignored_background_session', source='web.handlers.codex.record_plugin_activity', excluded=True) is not None
                    self.server.followups.pop(sid, None)
                if existed:
                    persist_observed(self.server)
                return
        if (name == 'UserPromptSubmit' and codex_task(payload) and isinstance(prompt, str)
                and prompt.strip().split('\n', 1)[0].rstrip() == CODEX_SUGGESTION_HEADER):
            return
        child_root = cli_continuations.root_for_child(sid, 'codex') if payload.get('provider') != 'trae' else None
        if child_root or payload.get('cli_runner'):
            target = payload.get('root_session_id') or child_root or sid
            now = time.time()
            with self.server.lock:
                if child_root:
                    remove_session_row(self.server.sessions, sid, reason='merged_cli_child', source='web.handlers.codex.record_plugin_activity')
                root_task = self.server.sessions.get(target)
                if root_task is not None:
                    root_task['last_activity_at'] = now
            return
        if name == 'Stop' and payload.get('provider') != 'trae':
            try:
                if not team_orchestrator.is_team_run_active(sid):
                    worktree_handlers.prepare_post_deploy_report_wait(self.server, sid)
            except Exception:
                pass
        key = hashlib.sha256(json.dumps({k: payload.get(k) for k in ('session_id', 'turn_id', 'hook_event_name', 'prompt', 'last_assistant_message')}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        now = time.time()
        dispatch_pending = False
        with self.server.lock:
            seen = getattr(self.server, 'plugin_hook_seen', {})
            self.server.plugin_hook_seen = {k: t for (k, t) in seen.items() if now - t < 15}
            if key in self.server.plugin_hook_seen or sid in self.server.excluded_sessions:
                return
            self.server.plugin_hook_seen[key] = now
            current = self.server.sessions.get(sid)
            if payload.get('provider') == 'trae':
                if current is None:
                    prompt = payload.get('prompt')
                    title = prompt.strip().splitlines()[0][:120] if isinstance(prompt, str) and prompt.strip() else 'TRAE 任务'
                    current = {'session_id': sid, 'title': title, 'created_at': now}
                    self.server.sessions[sid] = current
                cwd = payload.get('cwd')
                current.update(provider='trae', native_session_id=payload['native_session_id'], cwd=cwd,
                               project_name=Path(cwd).name if cwd else '本地任务', origin='app', endpoint='trae')
                if name != 'Stop':
                    current['app_unread'] = False
            if name == 'UserPromptSubmit':
                if current is None:
                    prompt_title = clean_automatic_title(payload.get('prompt'))
                    title = prompt_title.splitlines()[0][:120] if prompt_title else 'Untitled task'
                    current = {'session_id': sid, 'provider': 'codex', 'title': title, 'created_at': now}
                    self.server.sessions[sid] = current
                if payload.get('provider') != 'trae':
                    cwd_val = payload.get('cwd')
                    if isinstance(cwd_val, str) and cwd_val.strip() and not current.get('cwd'):
                        current['cwd'] = cwd_val.strip()
                        current.setdefault('project_name', Path(current['cwd']).name or '本地任务')
                    tpath_val = payload.get('transcript_path')
                    if isinstance(tpath_val, str) and tpath_val.strip():
                        tp = Path(tpath_val.strip())
                        if tp.is_file():
                            self.server.rollout_paths[sid] = tp
                current.update(observed_by_board=True, status_pending=False, status='running', turn_id=payload.get('turn_id'), updated_at=now, last_activity_at=now, last_event=name, prompt_at=now)
                _clear_settled_followup(self.server, sid)
                apply_session_origin(current, rollout_path=getattr(self.server, 'rollout_paths', {}).get(sid))
            elif name == 'PreToolUse' and payload.get('provider') == 'trae' and current:
                if payload.get('turn_id'):
                    current.update(observed_by_board=True, status_pending=False, status='running', turn_id=payload.get('turn_id'), updated_at=now, last_activity_at=now, last_event=name)
            elif name != 'PreToolUse' and current and (not current.get('turn_id') or not payload.get('turn_id') or current['turn_id'] == payload['turn_id']):
                if name == 'Stop' and payload.get('provider') == 'trae':
                    current['app_unread'] = True
                if name == 'Stop' and team_orchestrator.is_team_run_active(sid):
                    current.update(worker_status='completed', updated_at=now, last_activity_at=now, last_event=name)
                else:
                    current.update(observed_by_board=True, status_pending=False, status='completed', updated_at=now, last_activity_at=now, last_event=name)
                dispatch_pending = sid in pending_cli_followups(self.server)
        persist_observed(self.server)
        if name in {'Stop', 'StopFailure', 'SessionEnd'}:
            wake_worktree_waiters(self.server)
        if dispatch_pending:
            threading.Thread(target=dispatch_ready_cli_followups, args=(self.server,), daemon=True).start()

    def handle_hook(self):
        if not self.valid_local_tool():
            self.send_error(403)
            return
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            self.send_error(415)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 4096:
                raise ValueError('bad length')
            payload = json.loads(self.rfile.read(length))
            event = payload['event']
            session_id = payload['session_id']
            if event not in {'UserPromptSubmit', 'Stop', 'Interrupt'} or not isinstance(session_id, str) or (not session_id) or (len(session_id) > 128):
                raise ValueError('bad event')
            turn_id = payload.get('turn_id')
            if turn_id is not None and (not isinstance(turn_id, str) or len(turn_id) > 128):
                raise ValueError('bad turn')
            if event == 'Stop':
                try:
                    if not team_orchestrator.is_team_run_active(session_id):
                        worktree_handlers.prepare_post_deploy_report_wait(self.server, session_id)
                except Exception:
                    pass
            now = time.time()
            with self.server.lock:
                if session_id in self.server.excluded_sessions:
                    self.send_json(200, {'ok': True, 'ignored': 'subagent'})
                    return
                current = self.server.sessions.get(session_id)
                if event == 'UserPromptSubmit':
                    title = clean_automatic_title(payload.get('title')) or 'Untitled task'
                    if current is None:
                        current = {'session_id': session_id, 'provider': 'codex', 'title': title[:120], 'created_at': now}
                        self.server.sessions[session_id] = current
                    current.update(observed_by_board=True, status_pending=False, status='running', turn_id=turn_id, updated_at=now, last_activity_at=now, last_event=event, prompt_at=now)
                    _clear_settled_followup(self.server, session_id)
                    apply_session_origin(current, rollout_path=getattr(self.server, 'rollout_paths', {}).get(session_id))
                elif current is not None and (not current.get('turn_id') or not turn_id or current['turn_id'] == turn_id):
                    if event == 'Stop' and team_orchestrator.is_team_run_active(session_id):
                        current.update(worker_status='completed', updated_at=now, last_activity_at=now, last_event=event)
                    else:
                        current.update(observed_by_board=True, status_pending=False, status='completed', updated_at=now, last_activity_at=now, last_event=event)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid event'})
            return
        persist_observed(self.server)
        self.send_json(200, {'ok': True})
