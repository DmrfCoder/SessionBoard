"""HTTP handlers for Claude: new sessions, answers, stop, settings, approvals, follow-ups and the
Claude plugin's hooks and waits."""
import json
import logging
from tatai.core.dispatch_provenance import set_session_dispatch_source, enrich_dispatch_source
from pathlib import Path
import subprocess
import threading
import time
import uuid

import claude_followups as claude_queue
import claude_launch
import claude_sessions
import claude_statusline
import cli_continuations
import cli_turn_runner
from confirmation_gate import pending_board_request, read_enabled, set_enabled
import folder_picker
import followup_outbox
import observed_sessions
import session_hosts

from tatai.core import hook_bridge, hook_protocol, schedule_store
from tatai import paths
from tatai.core.approvals.policy import ASK as TIER_ASK, TURBO as TIER_TURBO
from tatai.core.dispatch import dispatch_ready_cli_followups, resolve_board_session, wake_worktree_waiters
from tatai.web.handlers import worktree
from tatai.web.handlers.worktree import (
    check_worktree_deploy_guard, main_readonly_prompt, observe_main_deploy_hook, worktree_deploy_prompt,
)
from tatai.core.worktree_guard import evaluate_main_readonly_guard
from tatai.core.followup_state import _clear_settled_followup, _is_cli_runner, pending_cli_followups
from tatai.core.observed import persist_observed
from tatai.core.permissions import _scheduled_launch
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.runner_identity import validate_hook_runner_claims
from tatai.core.prompts import (
    append_referenced_sessions_prompt,
    clean_automatic_title,
    editable_prompt,
    image_prompt,
    normalize_output_carrier,
    should_append_board_guidance,
    with_reply_style,
    with_visual_guidance,
)
from tatai.core.session_refs import SessionRefError, build_referenced_sessions_context, resolve_launch_references
from tatai.core.uploads import adopt_draft_images, claude_can_read_upload, draft_images, readable_upload_paths, is_video_id
from tatai.core.workspace import chat_folder
from tatai.hosts.claude.hooks import claude_stop_output, claude_unanswered_output, mark_claude_stopped
from tatai.hosts.claude.state import claude_prefs, claude_stops, claude_waits
from tatai.hosts.origins import apply_session_origin, read_claude_first_entrypoint
import tatai.paths  # for functions whose own local variable is called `paths`
from tatai.web.handlers.sessions import extract_launch_topic_patch, set_session_topic
from tatai.web.limits import MAX_PROMPT_CHARS


def _remember_background_turn(current, fstate):
    kind = fstate.get('system_trigger_kind') or current.get('_active_background_turn_kind')
    if kind not in worktree.BACKGROUND_SILENT_HANDOFF_TRIGGERS:
        request_id = fstate.get('client_request_id') or ''
        kind = 'post_deploy_continue' if request_id.startswith('worktree_post_deploy_') else 'schedule'
    current.update(last_turn_trigger_kind=kind, _active_background_turn_kind=kind)
    current.setdefault('_bg_prev_activity_at', current.get('last_activity_at'))
    current.setdefault('_bg_prev_app_unread', current.get('app_unread'))


def _notify_claude_events(board):
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()


def _summarize_claude_tool(tool_name, tool_input):
    """Format a concise 1-line tool summary (<= 100 chars) for Claude subagent hooks."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        return ''
    name = tool_name.strip()
    args = tool_input if isinstance(tool_input, dict) else {}
    detail = ''
    for key in ('description', 'file_path', 'path', 'pattern', 'query', 'url', 'command', 'prompt'):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw = val.strip().splitlines()[0]
            if key in {'file_path', 'path'} and '/' in raw:
                raw = Path(raw).name
            detail = ' '.join(raw.split())[:80]
            break
    text = f'调用 {name}' + (f'：{detail}' if detail else '')
    return text[:99].rstrip() + '…' if len(text) > 100 else text


def _claude_hook_questions(event):
    inputs = event.get('tool_input')
    if event.get('tool_name') != 'AskUserQuestion' or not isinstance(inputs, dict):
        return []
    questions = inputs.get('questions')
    if not isinstance(questions, list):
        return []
    return [
        question for question in questions
        if isinstance(question, dict) and isinstance(question.get('question'), str)
        and question['question'].strip()
    ]


def _claude_desktop_answer_from_transcript(event, pending):
    """Read only the current human turn, bounded to the rollout tail."""
    path = event.get('transcript_path')
    if not path:
        return None
    try:
        with Path(path).open('rb') as stream:
            stream.seek(0, 2)
            start = max(0, stream.tell() - 512 * 1024)
            stream.seek(start)
            if start:
                stream.readline()  # never parse a partial record
            lines = stream.read().splitlines()
    except OSError:
        return None
    calls, results = {}, []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if (not isinstance(record, dict) or record.get('isSidechain') or record.get('isMeta')
                or record.get('isCompactSummary') or record.get('isVisibleInTranscriptOnly')):
            continue
        if record.get('sessionId') not in (None, event.get('native_session_id')):
            continue
        message = record.get('message') or {}
        if not isinstance(message, dict):
            continue
        content = message.get('content')
        blocks = content if isinstance(content, list) else []
        tool_results = [block for block in blocks if isinstance(block, dict)
                        and block.get('type') == 'tool_result']
        result = record.get('toolUseResult')
        if record.get('type') == 'user' or message.get('role') == 'user':
            if not tool_results and not isinstance(result, dict) and claude_sessions._person_prompt(record):
                calls, results = {}, []
                continue
            if isinstance(result, dict) and result.get('answers') and not result.get('error'):
                valid = [block for block in tool_results if not block.get('is_error')]
                if tool_results and not valid:
                    continue
                tool_id = valid[0].get('tool_use_id') if valid else record.get('tool_use_id')
                results.append((tool_id, result, record.get('uuid')))
        for block in blocks:
            if (isinstance(block, dict) and block.get('type') == 'tool_use'
                    and block.get('name') == 'AskUserQuestion'):
                calls[block.get('id')] = _claude_hook_questions({
                    'tool_name': 'AskUserQuestion', 'tool_input': block.get('input'),
                })
    for tool_id, response, record_id in reversed(results):
        if pending and tool_id and pending.get('tool_use_id') not in (None, tool_id):
            continue
        questions = calls.get(tool_id) or response.get('questions') or (pending or {}).get('questions') or []
        parsed = hook_protocol.parse_claude_question_response(
            hook_protocol.bounded_tool_response(response), questions,
        )
        if parsed:
            return parsed, tool_id or record_id
    return None


def _extract_claude_context_updates(detail):
    """Extract non-empty context watermark fields from `claude_sessions.turn_metrics_summary`."""
    if not isinstance(detail, dict):
        return {}
    updates = {}
    ctx_tokens = detail.get('context_tokens')
    ctx_limit = detail.get('context_limit')
    if isinstance(ctx_tokens, int) and not isinstance(ctx_tokens, bool) and ctx_tokens > 0:
        updates['context_tokens'] = ctx_tokens
        if isinstance(ctx_limit, int) and not isinstance(ctx_limit, bool) and ctx_limit > 0:
            updates['context_limit'] = ctx_limit
    compactions = detail.get('compaction_count')
    if isinstance(compactions, int) and not isinstance(compactions, bool) and compactions > 0:
        updates['compaction_count'] = compactions
        if detail.get('last_compaction_at') is not None:
            updates['last_compaction_at'] = detail['last_compaction_at']
        if 'context_limit' not in updates and isinstance(ctx_limit, int) and not isinstance(ctx_limit, bool) and ctx_limit > 0:
            updates['context_limit'] = ctx_limit
    return updates


class ClaudeHandlers:
    """Claude: new sessions, answers, stop and settings, approvals and follow-ups, and the hooks of the Claude plugin."""

    def _claude_report_desktop_answer(self, event, root_sid, parsed, tool_id=None, pending=None):
        questions, answers = parsed
        tracker = hook_protocol.desktop_question_tracker(self.server)
        key = ('claude', root_sid)
        turn_id = event.get('turn_id') or event.get('prompt_id') or (pending or {}).get('turn_id')
        question_id = tool_id or hook_protocol.prompt_fingerprint(json.dumps(
            [turn_id, hook_protocol.canonical_question_key(questions), answers],
            ensure_ascii=False, sort_keys=True,
        ))
        dedupe_id = (None if tool_id else turn_id, question_id)
        content_fp = hook_protocol.question_reply_content_fingerprint(
            questions, answers, turn_id=turn_id,
        )
        aliases = [dedupe_id, ('content', content_fp) if content_fp else None]
        if not tracker.reserve_report_any(key, aliases):
            return None
        try:
            group = {'id': question_id, 'turn_id': turn_id, 'questions': questions}
            qa_policy = hook_bridge.notify_question_answered(
                self.server, root_sid, group, answers, provider='claude',
                delivery_channel='desktop_native', source='desktop_native',
                native_session_id=event.get('native_session_id'), cwd=event.get('cwd'),
                transcript_path=event.get('transcript_path'),
                is_child_continuation=False, cli_runner=False,
            )
            if qa_policy.get('_question_answered_delivery_failed'):
                return None
            tracker.mark_reported_all(key, aliases)
            tracker.clear_pending(key)
            svc = getattr(self.server, '_feishu_service', None)
            if svc is not None:
                try:
                    svc.notify_question_answered(root_sid)
                except Exception:
                    logging.getLogger(__name__).exception(
                        'Failed to notify Feishu of Claude desktop question answer',
                    )
            return qa_policy
        finally:
            tracker.release_report_all(key, aliases)

    def handle_claude_answer(self, session_id):
        try:
            payload = self.read_browser_json(32768)
            answers = payload.get('answers')
            if (not isinstance(answers, dict) or not answers
                    or any(not isinstance(v, str) or not v.strip() or len(v) > 4000 for v in answers.values())):
                raise ValueError('answers')
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            self.send_json(400, {'error': '答案格式不正确'})
            return
        waits = claude_waits(self.server)
        ticket = next((t for t in waits.pending(session_id, 'question') if t['id'] == payload.get('question_id')), None)
        if ticket is None or payload.get('turn_id', ticket['id']) != ticket['id']:
            self.send_json(409, {'error': '此问题已回答或已过期（可能已回到 Claude App 处理），请刷新看板', 'stale': True})
            return
        group = claude_queue.question_group(ticket)
        if set(answers) != {q['id'] for q in group['questions']}:
            self.send_json(400, {'error': '请回答本组所有问题'})
            return
        originals = ticket['detail']['questions']
        result = {originals[int(qid[1:])]['question']: answers[qid].strip() for qid in answers}
        with self.server.lock, waits.lock:
            live = waits.tickets.get(ticket['id'])
            if live is None or live.get('result') is not None or live.get('resolving'):
                self.send_json(409, {'error': '此问题已回答或正在提交，请刷新看板', 'stale': True})
                return
            live['resolving'] = True
        resolved = False
        try:
            hook_bridge.notify_question_answered(
                self.server, session_id, group, answers, provider='claude',
                delivery_channel='live_ticket', source='board',
            )
            with self.server.lock:
                resolved = waits.resolve(session_id, 'question', ticket['id'], result)
        finally:
            with self.server.lock, waits.lock:
                if waits.tickets.get(ticket['id']) is live:
                    live.pop('resolving', None)
        if not resolved:
            self.send_json(409, {'error': '此问题已回答或已过期，请刷新看板', 'stale': True})
            return
        try:
            from tatai.core import teams as _teams
            _teams.record_user_question_confirmation(
                session_id,
                result,
                source='board',
                provider='claude',
                ticket_id=ticket['id'],
            )
        except Exception:
            pass
        with self.server.lock:
            _clear_settled_followup(self.server, session_id)
        svc = getattr(self.server, '_feishu_service', None)
        if svc is not None:
            svc.notify_question_answered(session_id)
        self.send_json(200, {'ok': True, 'resolved': True, 'notice': '答案已提交，等待 Claude 接收'})

    def handle_create_claude_session(self, payload, *, launch=None):
        """Start a brand-new Claude session directly via non-interactive `claude -p` in Turbo mode."""
        from tatai.core.board import remove_session_row
        from tatai.web.routes import _notify_board_changed, _with_session_summary

        from tatai.web.handlers.followups import classify_handler_input, record_verified_input
        classification = classify_handler_input(self, payload, scheduled=_scheduled_launch.get())
        respond = launch.respond if launch else self.send_json
        prompt = payload.get('prompt')
        try:
            topic_patch = extract_launch_topic_patch(payload)
        except ValueError as exc:
            respond(400, {'error': str(exc)[:200]})
            return
        try:
            images = launch.images(payload) if launch else draft_images(payload.get('draftId'), payload.get('image_ids'))
        except ValueError:
            respond(400, {'error': '图片已失效，请重新添加后再发送'})
            return
        if not isinstance(prompt, str) or (not prompt.strip() and not images) or len(prompt) > MAX_PROMPT_CHARS:
            respond(400, {'error': f'请输入不超过 {MAX_PROMPT_CHARS} 字的任务内容'})
            return
        prompt = prompt.strip()
        try:
            resolved_refs = resolve_launch_references(self, payload, prompt, launch)
        except SessionRefError as exc:
            respond(exc.status, {'error': exc.message})
            return
        model, effort = payload.get('model') or None, payload.get('effort') or None
        try:
            cli_turn_runner.validate_model_effort('claude', model, effort)
        except ValueError:
            respond(400, {'error': '不支持的模型或思考深度'})
            return
        trust_now = False
        requires_original_trust = False
        if payload.get('chat') is True:
            root = chat_folder()
            trust_now = not claude_launch.is_trusted(root)
        elif payload.get('folderPath') is not None:
            folder, new_name = payload.get('folderPath'), payload.get('newFolder')
            if folder_picker.inside_home(folder) is None:
                respond(400, {'error': '请选择个人目录下的文件夹'})
                return
            # Folders chosen on the board are the user's own projects: trust them automatically.
            trust_now = bool(new_name) or not claude_launch.is_trusted(folder)
            try:
                root = folder_picker.target_folder(folder, new_name)
            except (ValueError, OSError) as exc:
                respond(400, {'error': str(exc)[:200]})
                return
        else:
            root = payload.get('projectId')
            trusted = {item['rootPath'] for item in claude_launch.trusted_projects()}
            if not isinstance(root, str) or root not in trusted:
                if not isinstance(root, str) or folder_picker.inside_home(root) is None:
                    respond(400, {'error': '请选择个人目录下的项目'})
                    return
                trust_now = True
        title = (prompt or ('查看视频' if images and all(is_video_id(p.name) for p in images) else '查看图片')).splitlines()[0][:120]
        project_name = Path(root).name if root else '本地任务'
        if launch:
            root = launch.prepare(root, 'claude', title, channel='cli', uses_claude=True,
                                  can_launch_main=not requires_original_trust)
            if root is None:
                return
            trust_now = trust_now and launch.record is None
        native = str(uuid.uuid4())
        session_id = session_hosts.register('claude', native, root)
        if launch:
            launch.bind(session_id, prompt=prompt)
        try:
            if trust_now:
                claude_launch.ensure_trusted_folder(root)
            output_carrier = normalize_output_carrier(payload.get('output_carrier'))
            paths = adopt_draft_images(images, session_id)
            context_block, _ = build_referenced_sessions_context(self.server, resolved_refs)
            question = append_referenced_sessions_prompt(image_prompt(prompt, paths, tool='Read'), context_block)
            if question and should_append_board_guidance(output_carrier):
                question = with_visual_guidance(question, host='claude', model=model, output_carrier=output_carrier)
                question = with_reply_style(question, output_carrier=output_carrier)
            full_prompt = worktree_deploy_prompt(question, launch.record if launch else None, board=self.server)
            readonly = bool(launch and launch.main_readonly)
            if readonly:
                full_prompt = main_readonly_prompt(full_prompt)
            hook_protocol.register_dispatch_intent(
                self.server, session_id=session_id, request_id=(payload.get('client_request_id')
                    or hook_protocol.extract_leading_request_id(prompt)),
                raw_text=prompt, delivered_prompt=full_prompt, input_kind=classification.input_kind, source=classification.source,
                provider='claude', has_images=bool(paths),
                preserve_classification=True,
            )
            record_verified_input(self.server, classification, session_id, prompt,
                                  dedupe_key=f'thread:{session_id}')
            perms = board_permissions(self.server)
            approvals = board_approvals(self.server)
            tier = TIER_ASK if readonly else perms.effective_tier_for('claude_cli')
            # Always keep the control channel: without it `claude -p` drops AskUserQuestion, so a
            # question (e.g. which topic archive to bind) degrades to a numbered list to type back.
            # Turbo still auto-allows every tool through the runner; only questions and safety-floor
            # requests reach the board.
            use_stdio = True

            def readonly_denial(_sid, _native, tool, tool_input):
                return evaluate_main_readonly_guard(tool, tool_input, repo_root=root)['reason']

            cmd = cli_turn_runner.build_claude_command(
                root,
                full_prompt,
                mode='new',
                target_native_id=native,
                title=title[:80],
                model=model,
                effort=effort,
                readable=readable_upload_paths(paths),
                upload_dirs=[tatai.paths.UPLOADS_DIR / session_id],
                usage_path=tatai.paths.CLAUDE_USAGE_PATH,
                permission_tier=tier,
                stdio_control=use_stdio,
                read_only=readonly,
                read_only_shell=readonly,
            )
            now = time.time()
            turn_id = f'claude-new-{native[:8]}'
            runner = cli_turn_runner.CliTurnRunner(
                'claude',
                root_session_id=session_id,
                cwd=root,
                command=cmd,
                env=cli_turn_runner.clean_cli_env(provider='claude', root_session_id=session_id,
                                                 data_dir=tatai.paths.DATA_DIR, port=tatai.paths.PORT),
                target_native_id=native,
                clean_prompt=prompt,
                turn_id=turn_id,
                data_dir=tatai.paths.DATA_DIR,
                on_change=self.server.update_followup,
                prompt=full_prompt if use_stdio else None,
                permission_tier=tier,
                stdio_control=use_stdio,
                approval_store=approvals,
                endpoint='claude_cli',
                question_waits=claude_waits(self.server),
                workspace_roots=[root] if root else (),
                ticket_ttl=perms.ttl_for('claude_cli'),
                read_only=readonly,
                read_only_tool_denial=readonly_denial if readonly else None,
            )
            with self.server.lock:
                self.server.sessions[session_id] = {
                    'session_id': session_id,
                    'provider': 'claude',
                    'native_session_id': native,
                    'title': title,
                    'cwd': root,
                    'project_name': project_name,
                    'created_at': now,
                    'updated_at': now,
                    'last_activity_at': now,
                    'prompt_at': now,
                    'turn_started_at': now,
                    'turn_id': turn_id,
                    'status': 'running',
                    'status_pending': False,
                    'created_by_board': True,
                    'observed_by_board': True,
                    'origin': 'board',
                    'endpoint': 'claude_cli',
                    **({'main_readonly': True} if readonly else {}),
                    **({'model': model} if model else {}),
                    **({'effort': effort} if effort else {}),
                }
                self.server.followups[session_id] = {
                    'provider': 'claude',
                    'status': 'running',
                    'error': None,
                    'approval': None,
                    'updated_at': now,
                    'submitted_at': now,
                    'original_prompt': prompt,
                    'bridge': runner,
                }
                persist_observed(self.server)
            if topic_patch:
                set_session_topic(self.server, session_id, topic_patch, require_existing=False)
            _notify_board_changed(self.server)
            runner.start()
            set_session_dispatch_source(self.server, session_id, payload.get('_resolved_dispatch_source'))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            with self.server.lock:
                removed = remove_session_row(self.server.sessions, session_id, reason='claude_launch_failed_rollback', source='web.handlers.claude.handle_create_claude_session')
                self.server.followups.pop(session_id, None)
                if removed is not None:
                    mark_deleted = getattr(self.server, 'mark_observed_deleted', None)
                    if callable(mark_deleted):
                        mark_deleted(session_id)
            if removed is not None:
                persist_observed(self.server)
                _notify_board_changed(self.server)
            respond(503, {'error': str(exc)[:300] or '启动 Claude 会话失败'})
            return
        body = {'threadId': session_id, 'hostId': 'claude', 'pending': False, 'launchId': native}
        if payload.get('_resolved_dispatch_source'):
            body['dispatch_source'] = enrich_dispatch_source(self.server, payload['_resolved_dispatch_source'])
        respond(201, body if launch else _with_session_summary(self, body))

    def handle_claude_stop(self, session_id):
        """Stop an active board CLI runner immediately, or signal a native Desktop App turn via hook."""
        from tatai.core import cli_restart_resume

        try:
            payload = self.read_browser_json(1024)
            if not isinstance(payload, dict):
                raise ValueError('payload')
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': '无效请求'})
            return
        if payload.get('cancel') is True:
            with self.server.lock:
                if session_id not in self.server.sessions:
                    self.send_json(404, {'error': '任务未被看板收录'})
                    return
                claude_stops(self.server).pop(session_id, None)
            _notify_claude_events(self.server)
            self.send_json(200, {'ok': True, 'canceled': True, 'notice': '已取消停止请求。'})
            return
        force = payload.get('force') is True
        with self.server.lock:
            task = self.server.sessions.get(session_id)
            if not task:
                self.send_json(404, {'error': '任务未被看板收录'})
                return
            expected = payload.get('turn_id')
            if isinstance(expected, str) and expected and task.get('turn_id') and expected != task['turn_id']:
                self.send_json(409, {'error': '任务轮次已变化，请刷新看板后重试'})
                return
            if cli_restart_resume.stop_pending_cli_restart_resume(self.server, session_id):
                persist_observed(self.server)
                _notify_claude_events(self.server)
                self.send_json(200, {'ok': True, 'status': 'stopped', 'notice': '已取消本轮重启续跑。'})
                return
            followup = self.server.followups.get(session_id)
            runner = followup.get('bridge') if followup and followup.get('status') in {'starting', 'running'} else None
            stop_req_id = followup.get('client_request_id') if followup else None
            if _is_cli_runner(runner):
                cli_restart_resume.clear_inflight_cli_turn(self.server, session_id, request_id=stop_req_id)
                claude_waits(self.server).drop_session(session_id, {'question'})
                runner.interrupt()
                if stop_req_id:
                    followup_outbox.sync_from_followup(session_id, stop_req_id, status='failed', stopped=True)
                self.send_json(202, {'ok': True, 'status': 'stopping', 'notice': '已立即终止当前 Claude CLI 任务。'})
                return
            orphaned = str(task.get('turn_id') or '').startswith('claude-cli-')
            if force:
                cli_restart_resume.clear_inflight_cli_turn(self.server, session_id)
                now = time.time()
                claude_stops(self.server).pop(session_id, None)
                claude_waits(self.server).drop_session(session_id, {'permission', 'question', 'standby'})
                started = task.pop('turn_started_at', None)
                if isinstance(started, (int, float)):
                    task['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                task.pop('current_turn_tokens', None)
                task.pop('current_turn_usage', None)
                task.update(status='completed', status_pending=False, last_event='board_stopped', updated_at=now)
                if followup and followup.get('status') in {'starting', 'running', 'waiting_relay', 'needs_approval'}:
                    followup.update(status='failed', stopped=True, error='这条追问已在看板上强制结束', updated_at=now)
                    if stop_req_id:
                        followup_outbox.sync_from_followup(session_id, stop_req_id, status='failed', stopped=True)
                has_queued = bool(pending_cli_followups(self.server).get(session_id))
            elif task.get('status') != 'running':
                self.send_json(409, {'error': '当前没有正在执行的任务'})
                return
            elif not orphaned:
                stops = claude_stops(self.server)
                if session_id not in stops:
                    stops[session_id] = time.time()
        if force:
            persist_observed(self.server)
            _notify_claude_events(self.server)
            if has_queued:
                dispatch_ready_cli_followups(self.server)
            self.send_json(200, {
                'ok': True,
                'status': 'stopped',
                'notice': '已在看板结束当前轮次；可直接在下方发送新消息继续。',
            })
            return
        if orphaned:
            # A board CLI turn without a live runner: its process is gone, so there is nothing to wait for.
            from tatai.hosts.claude.turns import end_orphaned_cli_turns
            if end_orphaned_cli_turns(self.server, session_id=session_id):
                self.send_json(202, {'ok': True, 'status': 'stopped',
                                     'notice': '这一轮的后台进程已不在（看板或电脑重启过），已直接结束。'})
                return
            with self.server.lock:
                claude_stops(self.server)[session_id] = time.time()
        self.send_json(202, {'ok': True, 'status': 'stopping',
                             'notice': '已请求停止：Claude 桌面会话做完当前这一步就会停下。'})

    def handle_claude_settings(self, session_id):
        """Confirmation plus Claude standby/away options; remote allow is local-only."""
        try:
            payload = self.read_browser_json(1024)
            if not isinstance(payload, dict) or not payload:
                raise ValueError('payload')
            if 'enabled' in payload and not isinstance(payload['enabled'], bool):
                raise ValueError('enabled 必须为布尔值')
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        with self.server.lock:
            known = session_id in self.server.sessions
        if not known:
            self.send_json(404, {'error': '任务未被看板收录'})
            return
        if 'remote_allow' in payload and not self.from_local_browser():
            self.send_json(403, {'error': 'forbidden', 'message': '仅允许在本机浏览器中修改远端免确认设置'})
            return
        try:
            prefs = claude_prefs(self.server).update(session_id, {k: payload[k] for k in ('standby_minutes', 'away', 'remote_allow') if k in payload})
        except ValueError as exc:
            self.send_json(400, {'error': str(exc)})
            return
        if 'enabled' in payload:
            set_enabled(session_id, payload['enabled'])
            if not payload['enabled']:
                with self.server.lock:
                    state = self.server.followups.get(session_id)
                    if state:
                        state['confirmation_pending'] = False
        if not prefs['standby_minutes']:
            claude_waits(self.server).drop_session(session_id, {'standby'})
        if not prefs['away']:
            claude_waits(self.server).drop_session(session_id, {'permission', 'question'})
        self.send_json(200, {'enabled': read_enabled(session_id), **prefs, 'claude': True, 'local': self.from_local_browser()})

    def claude_public_followup(self, session_id, public):
        """Overlay live queue notices on the Claude follow-up state."""
        if public and public.get('status') == 'waiting_session':
            public = dict(public)
            public['notice'] = public.get('notice') or '已排队：Claude 当前这一轮结束时立即通过 CLI 自动接力执行。'
        return public

    def handle_claude_followup(self, session_id):
        self._handle_cli_host_followup(session_id, 'claude')

    def handle_claude_approval(self, session_id):
        try:
            payload = self.read_browser_json(256)
            decision = payload.get('decision')
            if decision not in {'accept', 'decline'}:
                raise ValueError('decision')
            wanted = payload.get('ticket')
            if wanted is not None and not isinstance(wanted, str):
                raise ValueError('ticket')
        except PermissionError:
            self.send_json(403, {'error': '请求来源不是看板页面，请重新打开看板后再试'})
            return
        except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
            self.send_json(400, {'error': '无效的操作'})
            return
        via = 'local' if self.from_local_browser() else 'remote'

        def audit(result, tool=None):
            with (paths.DATA_DIR / 'claude-remote-decisions.log').open('a', encoding='utf-8') as out:
                out.write(json.dumps({'at': time.time(), 'session_id': session_id, 'decision': decision,
                                      'tool': tool, 'via': via, 'result': result}, ensure_ascii=False) + '\n')

        waits = claude_waits(self.server)
        pending = waits.pending(session_id, 'permission')
        # The card the person clicked names its ticket; prefer it, so a click never lands on a newer request.
        ticket = next((t for t in pending if t['id'] == wanted), None) or (pending[0] if pending else None)
        if not ticket:
            audit('no_pending')
            self.send_json(409, {'error': '当前没有待处理的批准请求（可能已回到 Claude App 处理）'})
            return
        tool = ticket['detail'].get('tool_name')
        if decision == 'accept' and via == 'remote' and not claude_prefs(self.server).get(session_id)['remote_allow']:
            audit('remote_locked', tool)
            self.send_json(403, {'error': '远程放行未开启：只能拒绝。如需远程放行，请先为该会话开启"允许远程放行"'})
            return
        if not waits.resolve(session_id, 'permission', ticket['id'], 'allow' if decision == 'accept' else 'deny'):
            audit('gone', tool)
            self.send_json(409, {'error': '批准请求已处理或已过期'})
            return
        audit('ok', tool)
        self.send_json(200, {'ok': True})

    def handle_claude_hook(self):
        try:
            import claude_hook_dispatch
            raw = self.read_plugin_json()
            event = claude_hook_dispatch.normalize(raw)
            if event['hook_event_name'] == 'UserPromptSubmit':
                for key in ('request_id', 'client_request_id', 'dispatch_request_id', 'input_kind', 'source',
                            'ephemeral', 'temporary', 'board_async_rewake', 'isolated_background'):
                    if key in raw:
                        event[key] = raw[key]
            validate_hook_runner_claims(self.server, 'claude', event)
            if event.get('subagent'):
                root_sid, is_child = event['session_id'], False
            else:
                root_sid, is_child = resolve_board_session(
                    self.server,
                    'claude',
                    event['session_id'],
                    event.get('native_session_id'),
                    event.get('root_session_id'),
                    event.get('cwd'),
                )
            event['root_board_sid'] = root_sid
            event['is_child_continuation'] = is_child
            native_desktop = not (event.get('subagent') or event.get('cli_runner') or is_child
                                  or raw.get('ephemeral') or raw.get('temporary') or raw.get('isolated_background'))
            tracker = hook_protocol.desktop_question_tracker(self.server) if native_desktop else None
            tracker_key = ('claude', root_sid)
            name = event['hook_event_name']
            if tracker and name in {'Stop', 'StopFailure', 'SessionEnd', 'UserPromptSubmit'}:
                tracker.clear_pending(tracker_key)
            if event['hook_event_name'] == 'PreToolUse':
                denial = check_worktree_deploy_guard(
                    self.server, event.get('root_session_id') or root_sid,
                    event.get('tool_name'), event.get('tool_input'), native_id=root_sid,
                    related_session_ids=(event['session_id'], event.get('native_session_id')),
                )
                if denial:
                    self.send_json(200, {'output': claude_queue.deny_tool_output(denial['reason']),
                                         'wait': None, 'session_id': root_sid})
                    return
            with self.server.lock:
                hook_bridge.mark_board_stop(self.server, event, claude_stops(self.server))
            policy = hook_bridge.request_policy(self.server, event)
            qa_policy = None
            if tracker and not event.get('board_stopped'):
                pending = tracker.get_pending(tracker_key)
                if name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion':
                    questions = _claude_hook_questions(event)
                    if questions and not (policy.get('block') or policy.get('stop_reason')):
                        tracker.remember_pending(
                            tracker_key, questions, tool_use_id=event.get('tool_use_id'),
                            turn_id=event.get('turn_id') or event.get('prompt_id'),
                        )
                elif name == 'PostToolUse' and event.get('tool_name') == 'AskUserQuestion':
                    tool_id = event.get('tool_use_id')
                    if pending and tool_id and pending.get('tool_use_id') not in (None, tool_id):
                        pending = None
                    questions = _claude_hook_questions(event) or (pending or {}).get('questions') or []
                    parsed = hook_protocol.parse_claude_question_response(event.get('tool_response'), questions)
                    if parsed:
                        qa_policy = self._claude_report_desktop_answer(
                            event, root_sid, parsed, tool_id or (pending or {}).get('tool_use_id'), pending,
                        )
                elif name == 'PreToolUse' and (pending or policy.get('block') or policy.get('stop_reason')):
                    recovered = _claude_desktop_answer_from_transcript(event, pending)
                    if recovered:
                        parsed, tool_id = recovered
                        qa_policy = self._claude_report_desktop_answer(event, root_sid, parsed, tool_id, pending)
                        if qa_policy is not None:
                            policy = hook_bridge.request_policy(self.server, event)
            policy_block = bool(policy.get('block'))
            pretool_block = event['hook_event_name'] == 'PreToolUse' and bool(policy_block or policy.get('stop_reason'))
            soft_question = pretool_block and not policy.get('enforced') and _claude_hook_questions(event)
            deploy_suppressed, watch_armed_at = self._claude_completion_context(
                event, continuing=bool(policy_block and event['hook_event_name'] == 'Stop'),
            )
            with self.server.lock:
                if pretool_block and not soft_question:
                    output, wait, continuing, standby_until = None, None, False, None
                else:
                    (output, wait, continuing, standby_until) = self.claude_decide(event)
                if event.get('board_stopped'):
                    policy = {}
                    policy_block = False
                if wait is None:
                    output = hook_bridge.merge_output(event, output, policy)
                    if qa_policy:
                        output = hook_bridge.merge_output(event, output, qa_policy)
                if policy_block and event['hook_event_name'] == 'Stop':
                    continuing = True
                post_io = self._record_claude_activity_locked(
                    event, continuing=continuing, standby_until=standby_until,
                    deploy_suppressed=deploy_suppressed, watch_armed_at=watch_armed_at,
                )
                if event.get('board_stopped'):
                    mark_claude_stopped(self.server.sessions.get(root_sid))
                    getattr(self.server, '_claude_active_subagents', {}).pop(root_sid, None)
                dispatch_pending = (
                    not continuing
                    and not is_child
                    and not event.get('cli_runner')
                    and event['hook_event_name'] in {'Stop', 'StopFailure', 'SessionEnd'}
                    and root_sid in pending_cli_followups(self.server)
                )
            trigger_feishu_question = wait is not None and wait.get('kind') == 'question'
            wake_waiters = event['hook_event_name'] in {'Stop', 'StopFailure', 'SessionEnd'} and not continuing
            sample_statusline = (
                not event.get('subagent') and not is_child and not event.get('cli_runner')
                and event['hook_event_name'] == 'Stop'
            )

            def _run_post_response():
                self._finish_claude_activity_io(post_io)
                observe_main_deploy_hook(self.server, event.get('root_session_id') or root_sid, event, output, wait=wait)
                if trigger_feishu_question:
                    svc = getattr(self.server, '_feishu_service', None)
                    if svc is not None:
                        try:
                            svc.trigger_scan(session_id=root_sid)
                        except TypeError:
                            svc.trigger_scan()
                if wake_waiters:
                    wake_worktree_waiters(self.server)
                if dispatch_pending:
                    threading.Thread(target=dispatch_ready_cli_followups, args=(self.server,), daemon=True).start()
                if sample_statusline:
                    try:
                        claude_statusline.trigger_background_sample(paths.DATA_DIR, min_age=30)
                    except Exception:
                        pass

            body = {'output': output, 'wait': wait, 'session_id': root_sid}
            executor = getattr(self.server, '_hook_executor', None)
            if executor is not None and executor.running:
                try:
                    self.send_json(200, body)
                finally:
                    executor.submit(root_sid or '__global__', _run_post_response)
            else:
                _run_post_response()
                self.send_json(200, body)
        except PermissionError:
            self.send_error(403)
        except (ValueError, TypeError, KeyError) as exc:
            self.send_json(400, {'error': str(exc)[:500]})
        except Exception as exc:
            self.send_json(503, {'error': str(exc)[:500]})

    def claude_decide(self, event):
        """Hook decision for Claude Desktop App observation, CLI delta injection, and CLI question cards."""
        name, sid = event['hook_event_name'], event['session_id']
        root_sid = event.get('root_board_sid') or sid
        is_child = bool(event.get('is_child_continuation'))
        cli_runner = bool(event.get('cli_runner')) or is_child
        none = (None, None, False, None)
        if event['subagent'] or root_sid in self.server.excluded_sessions:
            return none
        waits = claude_waits(self.server)
        stops = claude_stops(self.server)
        if not cli_runner and name in {'PreToolUse', 'PostToolUse'} and stops.pop(root_sid, None) is not None:
            waits.drop_session(root_sid, {'permission', 'question'})
            event['board_stopped'] = True
            return (claude_stop_output(name), None, False, None)
        if not cli_runner and name in {'UserPromptSubmit', 'Stop', 'StopFailure', 'SessionEnd'}:
            stops.pop(root_sid, None)
        if name == 'UserPromptSubmit':
            waits.drop_session(root_sid, {'standby', 'rewake', 'question', 'permission'})
            output = None
            if not cli_runner and not event['injected_prompt']:
                from board_hook_dispatch import append_goal_ledger_context

                delta = cli_continuations.consume_unsynced_for_app(root_sid)
                if not delta:
                    from tatai.core import teams
                    delta = teams.consume_worker_delta_for_desktop_hook(root_sid)
                if delta:
                    output = {'hookSpecificOutput': {
                        'hookEventName': 'UserPromptSubmit',
                        'additionalContext': delta['system_message'],
                    }}
                output = append_goal_ledger_context(self.server, event, root_sid, output)
            return output, None, False, None
        if name in {'SessionStart', 'Stop', 'StopFailure', 'SessionEnd'}:
            waits.drop_session(root_sid, {'standby', 'rewake', 'question', 'permission'})
            return none
        if name == 'PermissionRequest':
            # Never return a permission decision from the plugin hook: board CLI turns
            # are governed exclusively by the stdio permission host (`can_use_tool`),
            # and desktop turns are governed by Claude Desktop itself.
            return none
        if name == 'PreToolUse':
            fstate = self.server.followups.get(root_sid) or {}
            if cli_runner and fstate.get('confirmation_stage') == 'restating' and (pending_board_request(root_sid) or {}).get('phase') == 'restating':
                return (claude_queue.deny_tool_output('这是看板发起的需求复述轮次；本轮只复述并等待网页确认，不调用工具。'), None, False, None)
            if (event.get('tool_name') == 'Read' and root_sid in self.server.sessions
                    and root_sid not in self.server.excluded_sessions and claude_can_read_upload(root_sid, event.get('tool_input'))):
                return ({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow'}},
                        None, False, None)
            active_bridge = fstate.get('bridge') if isinstance(fstate, dict) else None
            stdio_active = bool(getattr(active_bridge, 'stdio_control', False)) and fstate.get('status') in {'starting', 'running'}
            guest_managed = fstate.get('guest_tool_policy') in {'readonly', 'owner_approval'}
            if cli_runner and not stdio_active and not guest_managed:
                questions = _claude_hook_questions(event)
                if questions:
                    ticket = waits.open(root_sid, 'question', claude_queue.HEADLESS_DECISION_TIMEOUT,
                                        {'questions': questions, 'tool_input': event['tool_input']})
                    return (None, {'ticket': ticket['id'], 'kind': 'question'}, False, None)
            return none
        return none

    def handle_claude_wait(self):
        """A Claude Hook process polls its question ticket while holding the CLI turn."""
        try:
            payload = self.read_plugin_json()
            ticket_id = payload.get('ticket')
            if not isinstance(ticket_id, str):
                raise ValueError('ticket')
        except PermissionError:
            self.send_error(403)
            return
        except (ValueError, TypeError, KeyError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        with self.server.lock:
            waits = claude_waits(self.server)
            ticket = waits.poll(ticket_id)
            if ticket is None:
                if payload.get('replay') is True and waits.renewable(ticket_id):
                    self.send_json(200, {'done': True, 'output': None, 'lost': True})
                else:
                    self.send_json(200, {'done': True, 'output': None})
                return
            sid, kind, now = ticket['session_id'], ticket['kind'], time.time()
            task = self.server.sessions.get(sid)
            output, done = None, False
            if sid in self.server.excluded_sessions or (now > ticket['deadline'] and ticket['result'] is None):
                done = True
                if kind in {'permission', 'question'} and sid not in self.server.excluded_sessions:
                    output = claude_unanswered_output(kind)
            elif kind in {'permission', 'question'} and claude_stops(self.server).pop(sid, None) is not None:
                output, done = claude_stop_output('PermissionRequest' if kind == 'permission' else 'PreToolUse'), True
                mark_claude_stopped(task, now)
                getattr(self.server, '_claude_active_subagents', {}).pop(sid, None)
            elif ticket['result'] is not None:
                result = ticket['result']
                if kind == 'permission':
                    output = claude_queue.permission_output(result)
                elif isinstance(result, dict) and isinstance(result.get('__direct_followup__'), str) and result['__direct_followup__'].strip():
                    output = claude_queue.deny_tool_output(
                        '用户跳过了提问选项卡片，直接发来了新的追问指示'
                        '（无需再次调用 AskUserQuestion 询问同一问题，请直接按以下用户追问继续执行）：\n\n'
                        + result['__direct_followup__'].strip()
                    )
                else:
                    output = claude_queue.answer_output(ticket['detail'].get('tool_input'), result)
                done = True
            if done:
                waits.close(ticket_id)
                if task and kind in {'permission', 'question'}:
                    task['needs_input'] = False
        self.send_json(200, {'done': done, 'output': output})

    def record_claude_activity(self, event, continuing=False, standby_until=None):
        """Drive Claude session observation from official Hook events while keeping child CLI runs merged."""
        deploy_suppressed, watch_armed_at = self._claude_completion_context(event, continuing)
        with self.server.lock:
            post_io = self._record_claude_activity_locked(
                event, continuing=continuing, standby_until=standby_until,
                deploy_suppressed=deploy_suppressed, watch_armed_at=watch_armed_at,
            )
        self._finish_claude_activity_io(post_io)

    def _claude_completion_context(self, event, continuing=False):
        name = event.get('hook_event_name')
        if name not in {'Stop', 'StopFailure', 'SessionEnd'} or continuing:
            return False, None
        sid = event['session_id']
        worktree.settle_background_periodic_watch(
            self.server, sid, has_error=name == 'StopFailure' or bool(
                event.get('error') or event.get('user_canceled') or event.get('board_stopped')),
        )
        watch_armed_at = schedule_store.session_watch_armed_at(sid)
        if name != 'Stop' or event.get('error') or event.get('user_canceled') or event.get('board_stopped'):
            return False, watch_armed_at
        try:
            from tatai.core import team_orchestrator
            if (not event.get('subagent')
                    and not event.get('is_child_continuation')
                    and not team_orchestrator.is_team_run_active(sid)):
                deploy_suppressed = worktree.prepare_post_deploy_report_wait(self.server, sid)
            else:
                deploy_suppressed = worktree.handoff_completion_suppressed(self.server, sid)
        except Exception:
            deploy_suppressed = False
        return deploy_suppressed, watch_armed_at

    def _record_claude_activity_locked(self, event, continuing=False, standby_until=None, *,
                                       deploy_suppressed=False, watch_armed_at=None):
        """Update in-memory Claude session state under `self.server.lock` and return deferred I/O work."""
        from tatai.core.board import remove_session_row
        name, sid = event['hook_event_name'], event['session_id']
        root_sid = event.get('root_board_sid') or sid
        is_child = bool(event.get('is_child_continuation'))
        cli_runner = bool(event.get('cli_runner')) or is_child
        now = time.time()
        if event['subagent']:
            sub_changed = False
            target_sid = root_sid
            current = self.server.sessions.get(target_sid)
            if current is None:
                mapped = cli_continuations.root_for_child(sid, 'claude')
                if mapped:
                    target_sid = mapped
                    current = self.server.sessions.get(target_sid)
            if (current is not None
                    and current.get('status') == 'running'
                    and target_sid not in self.server.excluded_sessions):
                current['subagent_activity_at'] = max(float(current.get('subagent_activity_at') or 0.0), now)
                if not worktree.is_background_turn_trigger(
                    followup=self.server.followups.get(target_sid), task=current,
                ):
                    current['last_activity_at'] = max(float(current.get('last_activity_at') or 0.0), now)
                sub_changed = True
                sub_map = getattr(self.server, '_claude_active_subagents', None)
                if sub_map is None:
                    sub_map = self.server._claude_active_subagents = {}
                bucket = sub_map.setdefault(target_sid, {})
                agent_id = event.get('agent_id')
                if name == 'SubagentStop':
                    if agent_id:
                        bucket.pop(agent_id, None)
                elif name in {'PreToolUse', 'PostToolUse'} and agent_id:
                    summary = _summarize_claude_tool(event.get('tool_name'), event.get('tool_input'))
                    prev_entry = bucket.get(agent_id) or {}
                    agent_name = (
                        (event.get('agent_type') or '').strip()[:80]
                        or prev_entry.get('name')
                        or f'子代理 {agent_id[:6]}'
                    )
                    bucket[agent_id] = {
                        'id': agent_id[:8],
                        'name': agent_name,
                        'summary': summary or prev_entry.get('summary') or '',
                        'updated_at': now,
                    }
                for aid in list(bucket):
                    if now - float(bucket[aid].get('updated_at') or 0.0) > 600:
                        bucket.pop(aid, None)
                if bucket:
                    ordered = sorted(
                        bucket.values(),
                        key=lambda x: (float(x.get('updated_at') or 0.0), x.get('name') or ''),
                        reverse=True,
                    )[:6]
                    current['active_subagents'] = [dict(x) for x in ordered]
                else:
                    sub_map.pop(target_sid, None)
                    current.pop('active_subagents', None)
            return {'notify_subagent': sub_changed} if sub_changed else None
        changed = False
        stats_path = None
        context_stats_path = None
        activity_gen = 0
        if root_sid in self.server.excluded_sessions or sid in self.server.excluded_sessions:
            return None
        if event.get('transcript_path'):
            transcripts = getattr(self.server, 'claude_transcripts', None)
            if transcripts is None:
                transcripts = self.server.claude_transcripts = {}
            transcripts[sid] = event['transcript_path']
        target_task = None
        if is_child:
            remove_session_row(self.server.sessions, sid, reason='merged_cli_child', source='web.handlers.claude._record_claude_activity_locked')
            root_task = self.server.sessions.get(root_sid)
            if root_task is not None:
                if not worktree.is_background_turn_trigger(
                    followup=self.server.followups.get(root_sid), task=root_task,
                ):
                    root_task['last_activity_at'] = now
                root_task['updated_at'] = now
                if name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion':
                    root_task['needs_input'] = True
                changed = True
                target_task = root_task
            if name in {'PostToolUse', 'Stop', 'StopFailure', 'SessionEnd'}:
                context_stats_path = event.get('transcript_path') or (getattr(self.server, 'claude_transcripts', None) or {}).get(sid)
        else:
            current = self.server.sessions.get(sid)
            fstate = self.server.followups.get(sid) or {}
            active_cli = cli_runner and _is_cli_runner(fstate.get('bridge')) and fstate.get('status') in {'starting', 'running'}
            person_prompt = name == 'UserPromptSubmit' and not event['injected_prompt']
            session_title = clean_automatic_title(event.get('session_title'))
            if current is None:
                if not person_prompt:
                    return None
                prompt = (editable_prompt(event.get('prompt')) or '').strip()
                if observed_sessions.is_ignored_background_session(
                    title=session_title or prompt,
                    prompt=prompt,
                ):
                    self.server.excluded_sessions.add(sid)
                    return None
                self.server.sessions[sid] = {'session_id': sid, 'created_at': now,
                                             'title': prompt.splitlines()[0][:120] if prompt else 'Claude 任务'}
                current = self.server.sessions[sid]
            cwd = event.get('cwd') or current.get('cwd')
            current.update(provider='claude', native_session_id=event['native_session_id'], observed_by_board=True)
            tpath_hint = event.get('transcript_path') or (getattr(self.server, 'claude_transcripts', None) or {}).get(sid)
            if apply_session_origin(current, entrypoint=event.get('entrypoint'), transcript_path=tpath_hint):
                changed = True
            if cwd:
                current.update(cwd=cwd, project_name=Path(cwd).name)
            if session_title:
                current['title'] = session_title
            if active_cli:
                if worktree.is_background_turn_trigger(followup=fstate, task=current):
                    _remember_background_turn(current, fstate)
                else:
                    current['last_activity_at'] = now
                current['updated_at'] = now
                if name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion':
                    current['needs_input'] = True
                    current['last_activity_at'] = now
                if name in {'PostToolUse', 'Stop', 'StopFailure', 'SessionEnd'}:
                    context_stats_path = tpath_hint
                changed = True
            elif name == 'UserPromptSubmit' or (name in {'PreToolUse', 'PostToolUse', 'PermissionRequest'} and current.get('status') == 'running'):
                if name == 'UserPromptSubmit':
                    current['prompt_at'] = now
                    current.pop('current_turn_tokens', None)
                    current.pop('current_turn_usage', None)
                    if (not event['injected_prompt'] and fstate.get('status') not in {'starting', 'running', 'waiting_session'}
                            and _clear_settled_followup(self.server, sid)):
                        fstate = {}
                        current.pop('_active_background_turn_kind', None)
                        current.pop('_bg_prev_activity_at', None)
                        current.pop('_bg_prev_app_unread', None)
                if name == 'UserPromptSubmit' and current.get('status') != 'running':
                    current['turn_started_at'] = now
                current.pop('standby_until', None)
                needs_input = name == 'PermissionRequest' or (name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion')
                if worktree.is_background_turn_trigger(followup=fstate, task=current):
                    _remember_background_turn(current, fstate)
                    if needs_input:
                        current['last_activity_at'] = now
                else:
                    current.pop('_bg_prev_activity_at', None)
                    current.pop('_bg_prev_app_unread', None)
                    current.update(last_turn_trigger_kind='human', last_activity_at=now, app_unread=False)
                current.update(status='running', status_pending=False, needs_input=needs_input,
                               updated_at=now, last_event=name)
                if event.get('prompt_id'):
                    current['turn_id'] = event['prompt_id']
                if name == 'PostToolUse':
                    context_stats_path = tpath_hint
                changed = True
            elif name == 'Notification' and event.get('notification_type') == 'permission_prompt':
                current.update(needs_input=True, last_activity_at=now, last_event=name)
                changed = True
            elif name == 'Stop' and continuing:
                current.update(status='running', status_pending=False, updated_at=now, last_event=name)
                if not worktree.is_background_turn_trigger(followup=fstate, task=current):
                    current['last_activity_at'] = now
                changed = True
            elif name in {'Stop', 'StopFailure', 'SessionEnd'} and (name != 'SessionEnd' or current.get('status') == 'running'):
                waiting_non_terminal = name == 'Stop' and deploy_suppressed
                is_bg = worktree.is_background_turn_trigger(current.get('last_turn_trigger_kind'),
                                                           followup=fstate, task=current)
                failed = name == 'StopFailure' or bool(event.get('error'))
                silent = worktree.silent_background_watch_handoff(
                    current, is_background_turn=is_bg, watch_armed_at=watch_armed_at,
                    has_error=failed or bool(event.get('user_canceled') or event.get('board_stopped')),
                )
                started = current.pop('turn_started_at', None)
                current.pop('current_turn_tokens', None)
                current.pop('current_turn_usage', None)
                turn_end = name in {'Stop', 'StopFailure'}
                current.pop('standby_until', None)
                current.pop('active_subagents', None)
                getattr(self.server, '_claude_active_subagents', {}).pop(sid, None)
                current.update(status='completed', status_pending=False, needs_input=False, updated_at=now, last_event=name)
                if not silent:
                    current.update(last_activity_at=now, app_unread=failed or ((turn_end or is_bg) and not waiting_non_terminal))
                seen_at = getattr(self.server, 'read_markers', {}).get(sid, 0)
                for field, snapshot in (('last_activity_at', '_bg_prev_activity_at'), ('app_unread', '_bg_prev_app_unread')):
                    if snapshot in current:
                        previous = current.pop(snapshot)
                        if silent:
                            if previous is None:
                                current.pop(field, None)
                            elif field == 'app_unread' and seen_at and seen_at >= (current.get('last_activity_at') or 0):
                                current[field] = False
                            else:
                                current[field] = previous
                current.pop('_active_background_turn_kind', None)
                if event.get('prompt_id') and name == 'Stop':
                    current['turn_id'] = event['prompt_id']
                if event.get('error'):
                    current['last_error'] = event['error']
                elif turn_end:
                    current.pop('last_error', None)
                if isinstance(started, (int, float)) and turn_end:
                    current['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                stats_path = self.server.claude_transcripts.get(sid) if hasattr(self.server, 'claude_transcripts') else None
                changed = True
            target_task = current
        if target_task is not None:
            activity_gen = int(target_task.get('_activity_gen') or 0) + 1
            target_task['_activity_gen'] = activity_gen
        return {
            'sid': sid,
            'root_sid': root_sid,
            'changed': changed,
            'stats_path': stats_path,
            'context_stats_path': context_stats_path,
            'activity_gen': activity_gen,
        }

    def _finish_claude_activity_io(self, post_io):
        """Run Claude transcript stats and observed-session persistence outside `self.server.lock`."""
        if not post_io:
            return
        if post_io.get('notify_subagent'):
            _notify_claude_events(self.server)
            return
        sid = post_io['sid']
        root_sid = post_io['root_sid']
        changed = post_io['changed']
        stats_path = post_io['stats_path']
        context_stats_path = post_io['context_stats_path']
        gen = int(post_io.get('activity_gen') or 0)
        if stats_path:
            stats = dict(claude_sessions.turn_stats(stats_path))
            detail = dict(claude_sessions.turn_metrics_summary(stats_path))
            if 'last_turn_usage' in detail:
                stats['last_turn_usage'] = detail['last_turn_usage']
            fallback_dur = detail.get('last_turn_duration_ms')
            first_ep = read_claude_first_entrypoint(stats_path)
            if 'model' in stats:
                cleaned_stat_model = observed_sessions.clean_model_name(stats.pop('model'))
                if cleaned_stat_model:
                    stats['model'] = cleaned_stat_model
            ctx_updates = _extract_claude_context_updates(detail)
            if stats or ctx_updates or first_ep or fallback_dur is not None:
                with self.server.lock:
                    current = self.server.sessions.get(sid)
                    if current is not None:
                        cur_gen = int(current.get('_activity_gen') or 0)
                        if 'model' in stats:
                            stat_model = stats.pop('model')
                            if not current.get('model') or cur_gen == gen:
                                current['model'] = stat_model
                        if stats and int(current.get('_turn_stats_gen') or 0) <= gen:
                            current.update(stats)
                            current['_turn_stats_gen'] = gen
                        if ctx_updates and int(current.get('_context_gen') or 0) <= gen:
                            current.update(ctx_updates)
                            if 'context_tokens' in ctx_updates and 'compaction_count' not in current:
                                current['compaction_count'] = int(detail.get('compaction_count') or 0)
                            current['_context_gen'] = gen
                        if fallback_dur is not None and current.get('last_turn_duration_ms') is None and int(current.get('_turn_stats_gen') or 0) <= gen:
                            current['last_turn_duration_ms'] = fallback_dur
                            current['_turn_stats_gen'] = gen
                        if first_ep and apply_session_origin(current, entrypoint=first_ep):
                            changed = True
        elif context_stats_path:
            detail = dict(claude_sessions.turn_metrics_summary(context_stats_path))
            ctx_updates = _extract_claude_context_updates(detail)
            if ctx_updates:
                with self.server.lock:
                    target = self.server.sessions.get(root_sid)
                    if target is not None and int(target.get('_context_gen') or 0) <= gen:
                        target.update(ctx_updates)
                        if 'context_tokens' in ctx_updates and 'compaction_count' not in target:
                            target['compaction_count'] = int(detail.get('compaction_count') or 0)
                        target['_context_gen'] = gen
                        changed = True
        if changed:
            persist_observed(self.server)
