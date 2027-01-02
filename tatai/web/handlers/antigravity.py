"""HTTP handlers for Antigravity: new sessions, transport mode, the desktop Sidecar's job queue,
answers, stop, settings, approvals, follow-ups and the Antigravity plugin's hooks and waits."""
import json
import copy
from tatai.core.dispatch_provenance import set_session_dispatch_source, enrich_dispatch_source
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid

import antigravity_app_sidecar
import antigravity_followups as antigravity_queue
import antigravity_launch
import antigravity_sessions
import cli_continuations
import cli_turn_runner
from confirmation_gate import pending_board_request, read_enabled, set_enabled
import folder_picker
import followup_outbox
import observed_sessions
import session_hosts

from tatai.core import archive_bridge, goal_anchor, goal_ledger, hook_bridge, hook_protocol, review_guard, schedule_store, teams as _teams
from tatai import identity, paths, storage
from tatai.core.approvals.policy import ASK as TIER_ASK
from tatai.core.dispatch import (
    dispatch_antigravity_sidecar_followup, dispatch_ready_cli_followups, launch_cli_followup_spec,
    mark_awaiting_confirmation, resolve_board_session, wake_worktree_waiters,
)
from tatai.core.followup_state import _clear_settled_followup, _is_cli_runner, pending_cli_followups
from tatai.core.ids import UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.permissions import _scheduled_launch
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.runner_identity import validate_hook_runner_claims
from tatai.core.prompts import (
    append_referenced_sessions_prompt, editable_prompt, image_prompt, normalize_output_carrier,
    should_append_board_guidance, with_reply_language, with_reply_style, with_visual_guidance,
)
from tatai.core.session_refs import SessionRefError, build_referenced_sessions_context, resolve_launch_references
from tatai.core.uploads import adopt_draft_images, antigravity_can_read_upload, draft_images
from tatai.core.workspace import chat_folder
from tatai.core.worktree_guard import (
    evaluate_antigravity_tool_call, evaluate_main_readonly_guard, sanitize_audit_command_preview,
)
from tatai.web.handlers.sessions import extract_launch_topic_patch, set_session_topic
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity.app import (
    _bind_antigravity_app_launch as _bind_app_launch,
    antigravity_desktop_bridge_ready,
    apply_antigravity_job_result,
    cancel_antigravity_invocation,
    direct_bridge_available,
    excluded_launch_conv_ids,
    resolve_project_id_for_cwd,
    run_direct_agentapi_job,
    supports_pre_tool_use_overwrite,
    wake_antigravity_app,
)
from tatai.hosts.antigravity.sidecar import SIDECAR_POLL_WAIT
from tatai.hosts.antigravity.state import (
    ANTIGRAVITY_TRANSPORT_MODES, _latest_antigravity_assistant_text, active_antigravity_desktop_takeover,
    antigravity_desktop_dispatch_lock, antigravity_desktop_takeovers, antigravity_is_headless,
    antigravity_launches, antigravity_prefs,
    antigravity_sidecar, antigravity_status, antigravity_stops, antigravity_waits, effective_antigravity_transport,
    get_antigravity_transport_mode, set_antigravity_transport_mode,
)
from tatai.hosts.antigravity.turns import _use_legacy_agy_cli, launch_antigravity_followup
from tatai.hosts.antigravity.watch import COMPLETION_GRACE_SECONDS, finish_background_activity
from tatai.hosts.claude.hooks import CLAUDE_STOP_REASON, mark_claude_stopped
from tatai.hosts.origins import apply_session_origin
import tatai.paths  # for functions whose own local variable is called `paths`
from tatai.web.handlers import worktree
from tatai.web.handlers.worktree import (
    WorktreeRequestError, antigravity_worktree_prompt, bound_worktree, check_worktree_deploy_guard,
    deploy_parent_for_session,
    finish_antigravity_launch, is_operator_worktree_exempt, main_readonly_prompt, main_readonly_root,
    observe_main_deploy_hook, worktree_deploy_prompt,
    recover_antigravity_launch,
)
from tatai.web.limits import MAX_PROMPT_CHARS


def _with_tool_overwrite(output, overwrite):
    if overwrite and output and output.get('decision') in {'allow', 'auto_approve'}:
        # The Desktop protocol documents "allow" for an approved rewrite.
        return {**output, 'decision': 'allow', 'overwrite': overwrite}
    return output


def _is_desktop_orchestration_tool(tool_name):
    return isinstance(tool_name, str) and (
        tool_name == 'tower_team_control' or tool_name.endswith('__tower_team_control')
    )


def _prefetch_worktree_overwrite_support(event):
    if (event['hook_event_name'] == 'PreToolUse' and event.get('tool_name') == 'run_command'
            and not event.get('cli_runner')):
        diagnostic = {}
        event['_worktree_supports_overwrite'] = supports_pre_tool_use_overwrite(
            event.get('hook_parent_pid'), diagnostic=diagnostic,
        )
        event['_worktree_overwrite_diagnostic'] = diagnostic


def _log_worktree_overwrite_outcome(audit, output):
    if audit is None or output is None:
        return
    blocked = hook_bridge._blocked(output, 'PreToolUse') or output.get('continue') is False
    result = 'deny' if blocked else ('overwrite' if output.get('overwrite') else 'allow')
    entry = {key: value for key, value in audit.items() if not key.startswith('_')}
    if result == 'deny':
        reason = output.get('reason') or output.get('message') or ''
        entry.update(tool_name=audit.get('_tool_name') or '',
                     guard_source=audit.get('_guard_source') or output.get('guard_source') or 'hook_policy',
                     deny_reason=' '.join(str(reason).split())[:160],
                     command_preview=audit.get('_command_preview') or '')
    logging.getLogger(__name__).warning('antigravity_worktree_guard %s', json.dumps({**entry, 'result': result}))


def _set_worktree_audit_source(event, source):
    audit = event.get('_worktree_overwrite_audit')
    if audit is None:
        audit = event['_worktree_overwrite_audit'] = {
            'session_id': event.get('root_session_id') or event.get('session_id'),
            'native_session_id': event.get('native_session_id'),
            'hook_parent_pid': event.get('hook_parent_pid'),
            **(event.get('_worktree_overwrite_diagnostic') or {}),
            '_tool_name': event.get('tool_name') or '',
            '_command_preview': sanitize_audit_command_preview(event.get('tool_input')),
        }
    audit['_guard_source'] = source


SIDECAR_NEW_TIMEOUT = 12.0
_HEARTBEAT_HOOK_EVENTS = frozenset({'PreToolUse', 'PostToolUse'})
_OBSERVED_PERSIST_THROTTLE_SECONDS = 5.0
_DESKTOP_CANCEL_STOP_WAIT_SECONDS = 1.0
_DESKTOP_TAKEOVER_TTL_SECONDS = 45.0


def _remember_background_turn(current, fstate):
    kind = fstate.get('system_trigger_kind') or current.get('_active_background_turn_kind')
    if kind not in worktree.BACKGROUND_SILENT_HANDOFF_TRIGGERS:
        request_id = fstate.get('client_request_id') or ''
        kind = 'post_deploy_continue' if request_id.startswith('worktree_post_deploy_') else 'schedule'
    current.update(last_turn_trigger_kind=kind, _active_background_turn_kind=kind)
    current.setdefault('_bg_prev_activity_at', current.get('last_activity_at'))
    current.setdefault('_bg_prev_app_unread', current.get('app_unread'))


def _extract_antigravity_hook_prompt(event):
    hook_prompt = (editable_prompt(event.get('prompt')) or '').strip()
    if event.get('raw_last_user_input'):
        bfollow, _ = antigravity_sessions.extract_board_followup(event['raw_last_user_input'])
        if bfollow is not None:
            cleaned_bt = antigravity_sessions._clean_board_title(bfollow)
            hook_prompt = cleaned_bt or ''
    return hook_prompt


def _observed_persist_snapshot(task):
    return (
        task.get('status'),
        task.get('title'),
        task.get('cwd'),
        task.get('model'),
        bool(task.get('needs_input')),
        bool(task.get('desktop_awaiting_question')),
        task.get('origin'),
    )


def _desktop_question_is_current(board, session_id, task, step_index):
    live = board.sessions.get(session_id)
    return bool(
        live and all(live.get(key) == task.get(key) for key in ('native_session_id', 'turn_id', 'prompt_at'))
        and live.get('answered_desktop_question_step') != step_index
        and session_id not in antigravity_stops(board)
        and live.get('last_event') != 'board_stopped'
        and not active_antigravity_desktop_takeover(board, session_id)
    )


def _desktop_native_question_event(event):
    return not any(event.get(key) for key in (
        'subagent', 'isolated_background', 'isolated_foreign_root', 'ephemeral',
        'is_child_continuation', 'cli_runner', '_desktop_isolated_background',
    ))


def _desktop_question_turn(event, task):
    identity = hook_protocol.host_turn_identity(event)
    return identity or task.get('_desktop_question_turn')


def _stash_desktop_question_context(board, root_sid, context, *, turn_id=None):
    if not isinstance(context, str) or not context.strip():
        return
    tracker = hook_protocol.desktop_question_tracker(board)
    key = ('antigravity', root_sid)
    previous = tracker.consume_context(key, turn_id=turn_id)
    contexts = list(dict.fromkeys(value for value in (previous, context) if value))
    tracker.stash_context(key, '\n\n'.join(contexts), turn_id=turn_id)


def _antigravity_board_driven_turn(board, event, root_sid, task):
    if 'board_driven_turn' in event:
        return event['board_driven_turn']
    fstate = board.followups.get(root_sid) or {}
    if (event.get('cli_runner') or event.get('is_child_continuation') or task.get('board_driven_turn')
            or (fstate.get('transport') == 'app_sidecar'
                and fstate.get('status') in {'starting', 'running', 'waiting_relay'})):
        return True
    raw_input = event.get('raw_last_user_input')
    if raw_input and antigravity_sessions.extract_board_followup(raw_input)[0] is not None:
        return True
    if event.get('tool_name') == 'ask_question':
        tpath = event.get('transcript_path') or (getattr(board, 'antigravity_transcripts', None) or {}).get(root_sid)
        return bool(tpath and antigravity_sessions.last_turn_is_board_followup(tpath))
    return False


def _correlate_antigravity_app_input(board, event, root_sid):
    """Use an active App dispatch when the host is still reporting an older input. Caller holds board.lock."""
    if event.get('is_child_continuation') or event.get('cli_runner'):
        return
    task = board.sessions.get(root_sid)
    raw = event.get('raw_last_user_input') or ''
    fingerprint = hook_protocol.prompt_fingerprint(raw) if raw.strip() else None
    previous = (task or {}).get('_last_hook_raw_input_fp')
    name = event['hook_event_name']
    if name in {'SessionStart', 'PreInvocation'} and fingerprint:
        event['_hook_raw_input_fp'] = fingerprint
        if task is not None:
            task['_last_hook_raw_input_fp'] = fingerprint
    fstate = board.followups.get(root_sid) or {}
    if fstate.get('transport') == 'app_sidecar' and fstate.get('status') in {'starting', 'running', 'waiting_relay'}:
        mid_turn = fstate.get('mid_turn_request_ids') or ()
        request_id = mid_turn[-1] if mid_turn else fstate.get('client_request_id')
    elif task is not None and task.get('status') == 'running':
        request_id = task.get('_mid_turn_request_id')
    else:
        if task is not None:
            task.pop('_mid_turn_request_id', None)
            if name == 'PreInvocation':
                task.pop('_native_input_displaced_request_id', None)
        return
    if not request_id:
        return
    envelope_id = hook_protocol.extract_leading_request_id(raw) or hook_protocol.extract_leading_request_id(
        event.get('protocol_prompt'),
    )
    displaced = (task or {}).get('_native_input_displaced_request_id')
    if name == 'PreInvocation' and fingerprint and previous and fingerprint != previous and not envelope_id:
        # A subsequent heartbeat with the same native input must not reclaim this dispatch.
        displaced = request_id
        if task is not None:
            task['_native_input_displaced_request_id'] = request_id
    if displaced == request_id and envelope_id == request_id and task is not None:
        task.pop('_native_input_displaced_request_id', None)
    if displaced == request_id and envelope_id != request_id:
        event.update(source='desktop_native', board_driven_turn=False)
    elif not fingerprint or envelope_id or fingerprint == previous or not previous:
        event.update(dispatch_request_id=request_id, board_driven_turn=True)


def _is_board_owned_antigravity_question(board, event, root_sid, task, *, board_driven):
    launch_id = event.get('launch_id') or task.get('launch_id')
    if (board_driven or task.get('created_by_board') or task.get('origin') == 'board'
            or task.get('is_team_worker') or task.get('is_team_root') or launch_id
            or antigravity_is_headless(board, root_sid, launch_id) or event.get('team_root_session_id')
            or _teams.is_team_session(root_sid) or _teams.root_for_worker_session(event['session_id'])
            or _teams.root_for_worker_session(root_sid)):
        return True
    tpath = event.get('transcript_path') or (getattr(board, 'antigravity_transcripts', None) or {}).get(root_sid)
    return antigravity_sessions.is_board_initiated_transcript(tpath)


_ANTIGRAVITY_READONLY_TOOLS = frozenset({
    'read_file', 'view_file', 'view_file_outline', 'view_code_item',
    'grep_search', 'find_by_name', 'list_dir', 'search_web', 'read_url_content',
    'ask_question', 'update_focus', 'update_steps', 'list_plugin_accounts',
})
_ANTIGRAVITY_CMD_TOOLS = frozenset({'run_command', 'send_command_input', 'command_status'})
_ANTIGRAVITY_EDIT_TOOLS = frozenset({
    'write_file', 'edit_file', 'write_to_file', 'replace_file_content',
    'multi_replace_file_content', 'delete_file', 'move_file',
})


def _bind_antigravity_app_launch(board, launch_id, conv_id, *, authoritative=False):
    from tatai.web.routes import _notify_board_changed

    with board.lock:
        info = antigravity_launches(board).get(launch_id)
        prev_sid = info.get('session_id') if isinstance(info, dict) else None
        prev_auth = bool(info.get('bound_authoritative')) if isinstance(info, dict) else False
        had_session = bool(prev_sid and prev_sid in board.sessions)
        topic_patch = dict(info.get('topic_meta') or {}) if isinstance(info, dict) else {}
        classification = info.get('human_input_classification') if isinstance(info, dict) else None
        initial_prompt = info.get('prompt') if isinstance(info, dict) else None
    from tatai.web.handlers.followups import record_verified_input
    sid = _bind_app_launch(board, launch_id, conv_id, authoritative=authoritative)
    if sid and classification is not None:
        record_verified_input(board, classification, sid, initial_prompt, dedupe_key=f'thread:{sid}')
    if sid and (sid != prev_sid or not had_session or (authoritative and not prev_auth)):
        if topic_patch:
            try:
                set_session_topic(board, sid, topic_patch, require_existing=False)
            except (OSError, ValueError):
                pass
        if main_readonly_root(board, launch_id):
            finish_antigravity_launch(board, launch_id, sid=sid)
        _notify_board_changed(board)
    return sid


def _notify_antigravity_events(board):
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()


def _record_antigravity_subagent_hook(parent_task, native_id, agent_name, event):
    """Apply a real-time Antigravity subagent hook onto its running parent session."""
    now = time.time()
    name = event.get('hook_event_name')
    tool_name = event.get('tool_name')
    sub_id = (native_id or '')[:8]
    display_name = (agent_name or '').strip()[:80] or '子代理'
    parent_task['subagent_activity_at'] = max(float(parent_task.get('subagent_activity_at') or 0.0), now)
    parent_task['last_activity_at'] = max(float(parent_task.get('last_activity_at') or 0.0), now)
    subs = [dict(x) for x in (parent_task.get('active_subagents') or []) if isinstance(x, dict)]
    if name in {'PreToolUse', 'PostToolUse', 'PreInvocation'}:
        if tool_name == 'swarm_wait':
            subs = [x for x in subs if x.get('id') != sub_id]
        else:
            prev = next((x for x in subs if x.get('id') == sub_id), None)
            summary = (
                antigravity_sessions.summarize_tool_activity(tool_name, event.get('tool_input'))
                if tool_name else ((prev or {}).get('summary') or '')
            )
            subs = [x for x in subs if x.get('id') != sub_id]
            subs.insert(0, {
                'id': sub_id,
                'name': display_name,
                'summary': summary,
                'updated_at': now,
            })
            subs = subs[:6]
    elif name == 'Stop' and event.get('fully_idle', True):
        subs = [x for x in subs if x.get('id') != sub_id]
    if subs:
        parent_task['active_subagents'] = subs
    else:
        parent_task.pop('active_subagents', None)
    return True


class AntigravityHandlers:
    """Antigravity: new sessions, the transport switch, the desktop Sidecar's job queue, answers, stop and settings, approvals and follow-ups, and the hooks of the Antigravity plugin."""

    def handle_antigravity_answer(self, session_id):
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
        waits = antigravity_waits(self.server)
        req_qid = payload.get('question_id')
        pending = waits.pending(session_id, 'question')
        desktop_match = None
        if isinstance(req_qid, str) and req_qid.startswith('desktop-'):
            inflight = hook_protocol.in_flight_question_registry(self.server)
            if not pending:
                if inflight.get(session_id) is not None:
                    inflight.wait_for_release(session_id, timeout=2.0)
                pending = waits.pending(session_id, 'question')
            if pending:
                desktop_match = self._match_live_desktop_question(session_id, payload, answers, pending)
            if desktop_match is None:
                if pending:
                    self.send_json(409, {'error': '问题已处理或会话状态已变化，请刷新看板', 'stale': True})
                else:
                    self._handle_antigravity_desktop_answer(session_id, payload, answers)
                return
            ticket, _, _ = desktop_match
        else:
            ticket = next((t for t in pending if t['id'] == req_qid), None)
            if ticket is None or payload.get('turn_id', req_qid) != req_qid:
                self.send_json(409, {'error': '此问题已回答或已过期（可能已回到 Antigravity 处理），请刷新看板', 'stale': True})
                return
        group = antigravity_queue.question_group(ticket)
        if set(answers) != {q['id'] for q in group['questions']}:
            self.send_json(400, {'error': '请回答本组所有问题'})
            return
        originals = ticket['detail']['questions']
        answers = {qid: answer.strip() for qid, answer in answers.items()}
        result = {originals[int(qid[1:])]['question']: answer for qid, answer in answers.items()}
        step_index = ticket['detail'].get('step_index')
        with self.server.lock:
            if desktop_match is not None:
                _, task, step_index = desktop_match
                if not _desktop_question_is_current(self.server, session_id, task, step_index):
                    self.send_json(409, {'error': '此问题已回答或已过期，请刷新看板', 'stale': True})
                    return
            # Waits.pending() returns snapshots. Claim the stored ticket before releasing board.lock.
            with waits.lock:
                live_ticket = waits.tickets.get(ticket['id'])
                if (live_ticket is None or live_ticket.get('result') is not None
                        or live_ticket.get('resolving') or time.time() > live_ticket['deadline']):
                    live_ticket = None
                else:
                    live_ticket['resolving'] = True
        if live_ticket is None:
            self.send_json(409, {'error': '此问题已回答或已过期，请刷新看板', 'stale': True})
            return
        resolved = None
        try:
            if step_index is None:
                with self.server.lock:
                    path = (getattr(self.server, 'antigravity_transcripts', {}) or {}).get(session_id)
                desktop = antigravity_sessions.pending_desktop_question(path) if path else None
                if desktop and hook_protocol.canonical_question_key(desktop['questions']) == hook_protocol.canonical_question_key(originals):
                    step_index = desktop['step_index']
            receipt = hook_bridge.notify_question_answered(
                self.server, session_id, group, answers, provider='antigravity',
                delivery_channel='live_ticket', source='board',
            )
            with self.server.lock:
                resolved = waits.resolve(session_id, 'question', ticket['id'], result)
                live = self.server.sessions.get(session_id)
                if resolved and live is not None and step_index is not None:
                    live['answered_desktop_question_step'] = step_index
                    live.pop('desktop_awaiting_question', None)
                if resolved:
                    tracker = hook_protocol.desktop_question_tracker(self.server)
                    content_fp = hook_protocol.question_reply_content_fingerprint(
                        originals, answers, turn_id=((live or {}).get('_desktop_question_turn'),
                                                    (live or {}).get('_desktop_question_epoch', 0)),
                    )
                    aliases = [('desktop-native', step_index)] if step_index is not None else []
                    if content_fp:
                        aliases.append(('content', content_fp))
                    tracker.mark_reported_all(('antigravity', session_id), aliases)
                    tracker.clear_pending(('antigravity', session_id))
                    _stash_desktop_question_context(
                        self.server, session_id, (receipt or {}).get('context'),
                        turn_id=(live or {}).get('_desktop_question_turn'),
                    )
        except Exception:
            logging.getLogger(__name__).exception('Unable to submit Antigravity answer for %s', session_id)
        finally:
            with self.server.lock, waits.lock:
                live_ticket.pop('resolving', None)
        if resolved is None:
            self.send_json(503, {'error': '提交答案失败，请重试'})
            return
        if not resolved:
            self.send_json(409, {'error': '此问题已回答或已过期，请刷新看板', 'stale': True})
            return
        try:
            from tatai.core import teams as _teams
            _teams.record_user_question_confirmation(
                session_id,
                result,
                source='board',
                provider='antigravity',
                ticket_id=ticket['id'],
            )
        except Exception:
            pass
        with self.server.lock:
            _clear_settled_followup(self.server, session_id)
        svc = getattr(self.server, '_feishu_service', None)
        if svc is not None:
            svc.notify_question_answered(session_id)
        self.send_json(200, {'ok': True, 'resolved': True, 'notice': '答案已提交，等待 Antigravity 接收'})

    def _desktop_question_snapshot(self, session_id):
        with self.server.lock:
            task = dict(self.server.sessions.get(session_id) or {})
            tpath_hint = (getattr(self.server, 'antigravity_transcripts', None) or {}).get(session_id)
        if not task:
            return task, None
        tpath = tpath_hint or antigravity_sessions.find_transcript(task.get('native_session_id'))
        return task, antigravity_sessions.pending_desktop_question(tpath) if tpath else None

    def _matches_desktop_card(self, session_id, payload, step_index):
        req_qid = payload.get('question_id')
        qid = f'desktop-{step_index}'
        return payload.get('turn_id', req_qid) == req_qid and (
            req_qid == f'{qid}:{session_id}'
            or (req_qid == qid and not getattr(self, '_routed_antigravity_desktop_question', False))
        )

    def _match_live_desktop_question(self, session_id, payload, answers, pending):
        task, desktop = self._desktop_question_snapshot(session_id)
        if not task:
            return None
        if desktop is None:
            try:
                step_index = int(payload['question_id'][len('desktop-'):].split(':', 1)[0])
            except ValueError:
                return None
        else:
            step_index = desktop['step_index']
        if not self._matches_desktop_card(session_id, payload, step_index):
            return None
        desktop_questions = None
        canonical_key = None
        if desktop is not None:
            group = antigravity_queue.question_group({'id': payload['question_id'], 'detail': desktop})
            desktop_questions = {q['id']: q['question'] for q in group['questions']}
            canonical_key = hook_protocol.canonical_question_key(desktop['questions'])
        exact = []
        matches = []
        for ticket in pending:
            detail = ticket['detail']
            live_step = detail.get('step_index')
            live_key = detail.get('canonical_key')
            if (live_step is not None and live_step != step_index
                    or canonical_key is not None and live_key is not None and live_key != canonical_key):
                continue
            group = antigravity_queue.question_group(ticket)
            questions = {q['id']: q['question'] for q in group['questions']}
            if answers.keys() != questions.keys():
                continue
            if live_step == step_index and live_key and (canonical_key is None or live_key == canonical_key):
                exact.append(ticket)
            elif (desktop_questions is None and len(pending) == 1) or questions == desktop_questions:
                matches.append(ticket)
        matches = exact or matches
        return (matches[0], task, step_index) if len(matches) == 1 else None

    def _handle_antigravity_desktop_answer(self, session_id, payload, answers):
        """Answer a pending desktop `ask_question` from the board by continuing the session with the user's choices."""
        req_qid = payload.get('question_id') or ''
        task, pending_q = self._desktop_question_snapshot(session_id)
        if not task:
            self.send_json(404, {'error': '任务未被看板收录'})
            return
        if not pending_q or not self._matches_desktop_card(session_id, payload, pending_q['step_index']):
            self.send_json(409, {'error': '此问题已回答或已过期（可能已回到 Antigravity 处理），请刷新看板', 'stale': True})
            return
        group = antigravity_queue.question_group({'id': req_qid, 'detail': pending_q})
        if set(answers) != {q['id'] for q in group['questions']}:
            self.send_json(400, {'error': '请回答本组所有问题'})
            return
        answers = {qid: answer.strip() for qid, answer in answers.items()}
        lines = ['以下是我在会话看板对你上一个提问的答复（无需重复调用 ask_question 询问同一问题，请直接按以下选择继续执行）：']
        desktop_answers = {}
        for idx, item in enumerate(pending_q['questions']):
            qtext = item.get('question') or f'问题 {idx + 1}'
            ans = answers[f'q{idx}']
            lines.append(f'- {qtext}：{ans}')
            desktop_answers[qtext] = ans
        clean_reply = '\n'.join(lines)
        request_id = payload.get('client_request_id')
        if not isinstance(request_id, str) or not antigravity_queue.REQUEST_ID.fullmatch(request_id):
            request_id = 'ans_' + uuid.uuid4().hex[:16]
        now = time.time()
        step_index = pending_q['step_index']
        qid = f'desktop-{step_index}'
        native_id = task.get('native_session_id')
        use_app = antigravity_desktop_bridge_ready(self.server, native_id)
        can_continue = use_app or antigravity_launch.resolve_agy()
        with self.server.lock:
            if (not _desktop_question_is_current(self.server, session_id, task, step_index)
                    or hook_protocol.in_flight_question_registry(self.server).get(session_id) is not None
                    or antigravity_waits(self.server).pending(session_id, 'question')):
                self.send_json(409, {'error': '问题已处理或会话状态已变化，请刷新看板', 'stale': True})
                return
            if not can_continue:
                self.send_json(503, {'error': 'Antigravity 桌面桥接离线且本机未找到 agy CLI，请打开 Antigravity 后重试'})
                return
            takeover = {
                'step_index': step_index, 'request_id': request_id, 'started_at': now,
                'expires_at': now + _DESKTOP_TAKEOVER_TTL_SECONDS,
                'cancel_stop_seen': False, 'dispatched': False,
            }
            takeovers = antigravity_desktop_takeovers(self.server)
            takeovers[session_id] = takeover
        team_root_sid = _teams.root_for_worker_session(session_id) or (
            session_id if _teams.is_team_session(session_id) else None
        )
        output_carrier = normalize_output_carrier(payload.get('output_carrier'))
        raw_prompt = with_reply_language(clean_reply)
        if not (team_root_sid or task.get('is_team_worker')) and should_append_board_guidance(output_carrier):
            raw_prompt = with_visual_guidance(
                raw_prompt, host='antigravity', model=task.get('model'), output_carrier=output_carrier,
            )
            raw_prompt = with_reply_style(raw_prompt, output_carrier=output_carrier)
        envelope = antigravity_queue.delivery_text(raw_prompt, request_id)
        pre_baseline_count = 0
        if team_root_sid:
            try:
                from tatai.core.transcripts import read_raw_host_transcript
                pre_baseline_count = len((read_raw_host_transcript(self.server, session_id) or {}).get('messages') or [])
            except Exception:
                pre_baseline_count = 0
        try:
            question_reply = hook_protocol.build_question_reply(
                req_qid, pending_q['questions'], answers, 'desktop_takeover', source='board_desktop',
            )
            hook_bridge.notify_question_answered(
                self.server, session_id, group, answers, provider='antigravity',
                delivery_channel='desktop_takeover', source='board_desktop',
            )
            hook_protocol.register_dispatch_intent(
                self.server, request_id=request_id, session_id=session_id, raw_text=clean_reply,
                delivered_prompt=envelope, input_kind='question_answer', source='board_desktop',
                provider='antigravity', question_reply=question_reply,
            )
            queued_for_app = self._continue_antigravity_desktop_answer(
                session_id, task, takeover, step_index, request_id, clean_reply, raw_prompt, envelope,
                use_app=use_app, question_reply=question_reply,
            )
            tracker = hook_protocol.desktop_question_tracker(self.server)
            with self.server.lock:
                live = self.server.sessions.get(session_id) or {}
                content_fp = hook_protocol.question_reply_content_fingerprint(
                    pending_q['questions'], answers,
                    turn_id=(live.get('_desktop_question_turn'), live.get('_desktop_question_epoch', 0)),
                )
            aliases = [('desktop-native', step_index)] if step_index is not None else []
            if content_fp:
                aliases.append(('content', content_fp))
            tracker.mark_reported_all(('antigravity', session_id), aliases)
            tracker.clear_pending(('antigravity', session_id))
        except Exception as exc:
            with self.server.lock:
                if takeovers.get(session_id) is takeover:
                    takeovers.pop(session_id)
            status = 409 if isinstance(exc, InterruptedError) else 503
            error = {'error': f'提交答案并继续执行失败：{str(exc)[:300]}'}
            if status == 409:
                error['stale'] = True
            self.send_json(status, error)
            return
        try:
            _teams.record_user_question_confirmation(
                session_id,
                desktop_answers,
                source='board_desktop',
                provider='antigravity',
                ticket_id=f'{qid}:{session_id}',
            )
        except Exception:
            pass
        team_resumed = False
        if team_root_sid:
            try:
                from tatai.core import team_orchestrator as _team_orch
                team_resumed = bool(_team_orch.resume_team_for_answered_desktop_worker(
                    self.server,
                    team_root_sid,
                    session_id,
                    baseline_count=pre_baseline_count,
                    harness='app' if queued_for_app else 'cli',
                ))
            except Exception:
                logging.getLogger(__name__).exception(
                    'Unable to resume inactive team %s after desktop question answer for worker %s',
                    team_root_sid,
                    session_id,
                )
        svc = getattr(self.server, '_feishu_service', None)
        if svc is not None:
            svc.notify_question_answered(session_id)
        events = getattr(self.server, 'events', None)
        if events is not None:
            with events:
                self.server.event_seq = getattr(self.server, 'event_seq', 0) + 1
                events.notify_all()
        if queued_for_app:
            notice = '答案已提交，已自动恢复协同并等待 Antigravity 桌面端接收' if team_resumed else '答案已提交，等待 Antigravity 桌面端接收'
            self.send_json(200, {'ok': True, 'resolved': False, 'notice': notice})
        else:
            notice = '答案已提交，已自动恢复协同继续执行' if team_resumed else '答案已提交，已自动继承上下文继续执行'
            self.send_json(200, {'ok': True, 'resolved': True, 'notice': notice})

    def _continue_antigravity_desktop_answer(
        self, sid, task, takeover, step_index, request_id, clean_reply, raw_prompt, envelope, *, use_app, question_reply,
    ):
        board = self.server
        native_id = task.get('native_session_id')
        takeovers = antigravity_desktop_takeovers(board)
        try:
            if use_app:
                use_app = cancel_antigravity_invocation(native_id)
                if use_app:
                    deadline = time.monotonic() + _DESKTOP_CANCEL_STOP_WAIT_SECONDS
                    while time.monotonic() < deadline:
                        with board.lock:
                            if takeovers.get(sid) is not takeover or takeover['cancel_stop_seen']:
                                break
                        time.sleep(0.05)
                elif not antigravity_launch.resolve_agy():
                    raise RuntimeError('Antigravity 桌面端未确认取消原提问，请重试')

            with antigravity_desktop_dispatch_lock(sid):
                with board.lock:
                    live = board.sessions.get(sid)
                    if (not live or live.get('native_session_id') != native_id
                            or live.get('turn_id') != task.get('turn_id')
                            or live.get('prompt_at') != task.get('prompt_at')
                            or active_antigravity_desktop_takeover(board, sid) is not takeover
                            or sid in antigravity_stops(board)
                            or live.get('last_event') == 'board_stopped'
                            or live.get('answered_desktop_question_step') == step_index
                            or antigravity_waits(board).pending(sid, 'question')):
                        raise InterruptedError('会话状态已变化，请刷新看板')
                    previous = dict(live)
                    previous_followup = board.followups.get(sid)
                    if isinstance(previous_followup, dict):
                        previous_followup = dict(previous_followup)
                    now = time.time()
                    updates = {
                        'answered_desktop_question_step': step_index, 'needs_input': False,
                        'last_activity_at': now, 'updated_at': now,
                    }
                    if use_app:
                        takeover['dispatched'] = True
                        takeover['expires_at'] = now + _DESKTOP_TAKEOVER_TTL_SECONDS
                    else:
                        updates['board_driven_turn'] = True
                        takeovers.pop(sid)
                    live.pop('desktop_awaiting_question', None)
                    live.update(updates)
                    _clear_settled_followup(board, sid)
                try:
                    with board.lock:
                        board.record_followup_request(sid, request_id)
                    spec = {
                        'provider': 'antigravity', 'clean_prompt': clean_reply,
                        'raw_prompt': raw_prompt, 'prompt': envelope, 'request_id': request_id,
                        'input_kind': 'question_answer', 'intent_source': 'board_desktop',
                        'question_reply': question_reply,
                    }
                    if use_app:
                        if task.get('is_team_worker') or _teams.root_for_worker_session(sid):
                            spec['internal_team_step'] = True
                        for key in ('guest_tool_policy', 'workflow_read_only', 'guest_name'):
                            if (previous_followup or {}).get(key):
                                spec[key] = previous_followup[key]
                        dispatch_antigravity_sidecar_followup(board, sid, spec)
                    elif main_readonly_root(board, sid):
                        launch_cli_followup_spec(board, sid, spec)
                    else:
                        launch_antigravity_followup(
                            board, sid, clean_prompt=clean_reply, cwd=task.get('cwd'), effort=None,
                            image_paths=[], model=None, native=native_id or sid, prompt=envelope,
                            read_only=False, request_id=request_id, stage=None, task=task,
                        )
                except Exception:
                    with board.lock:
                        live = board.sessions.get(sid)
                        if live is not None and live.get('answered_desktop_question_step') == step_index:
                            for key in (*updates, 'desktop_awaiting_question'):
                                if key in previous:
                                    live[key] = previous[key]
                                else:
                                    live.pop(key, None)
                            live.update(desktop_awaiting_question=True, needs_input=True)
                        state = board.followups.get(sid)
                        if state is None or state.get('client_request_id') == request_id:
                            if previous_followup is None:
                                board.followups.pop(sid, None)
                            else:
                                board.followups[sid] = previous_followup
                    self.server.bump_event_seq()
                    raise
        except Exception:
            with board.lock:
                if takeovers.get(sid) is takeover:
                    takeovers.pop(sid)
            raise
        return use_app

    def handle_set_antigravity_transport(self):
        try:
            payload = self.read_browser_json(1024)
            if not isinstance(payload, dict):
                raise ValueError('payload')
            perms = board_permissions(self.server)
            allow_remote = perms.allow_remote_settings or bool(getattr(self.server, 'allow_remote_settings', False))
            if not self.from_local_browser() and not allow_remote:
                self.send_json(403, {'error': 'forbidden', 'message': '远程设备默认不能修改全局通道设置'})
                return
            mode = payload.get('mode')
            if mode not in ANTIGRAVITY_TRANSPORT_MODES:
                raise ValueError('Antigravity 通道只能是 app 或 cli')
            set_antigravity_transport_mode(mode)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        except OSError as exc:
            self.send_json(503, {'error': str(exc)[:200]})
            return
        with self.server.events:
            self.server.event_seq += 1
            self.server.events.notify_all()
        self.send_json(200, {'ok': True, 'mode': mode, 'antigravity': antigravity_status(self.server)})

    def handle_antigravity_sidecar_poll(self):
        try:
            payload = self.read_plugin_json()
        except PermissionError:
            self.send_error(403)
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        worker_id = payload.get('worker_id')
        pid = payload.get('pid')
        has_agentapi = bool(payload.get('has_agentapi', True))
        raw_support = payload.get('supports_send_model')
        supports_send_model = raw_support if isinstance(raw_support, bool) else False
        raw_port = payload.get('hub_port')
        hub_port = raw_port if type(raw_port) is int and 1 <= raw_port <= 65535 else None
        raw_wait = payload.get('wait_seconds')
        if isinstance(raw_wait, (int, float)) and not isinstance(raw_wait, bool):
            wait_seconds = max(0.0, min(float(raw_wait), SIDECAR_POLL_WAIT))
        else:
            wait_seconds = SIDECAR_POLL_WAIT

        def _notify_connected():
            with self.server.events:
                self.server.event_seq += 1
                self.server.events.notify_all()

        job = antigravity_sidecar(self.server).poll(
            worker_id=worker_id if isinstance(worker_id, str) else None,
            pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
            has_agentapi=has_agentapi,
            supports_send_model=supports_send_model,
            hub_port=hub_port,
            wait_seconds=wait_seconds,
            on_connect=_notify_connected,
        )
        if job:
            record = bound_worktree(
                self.server, job.get('session_id'), launch_id=job.get('launch_id'),
                native_id=job.get('native_session_id'),
            )
            if record and (project_id := resolve_project_id_for_cwd(record['repo_root'])):
                job['project_id'] = project_id
            elif job.get('launch_id'):
                with self.server.lock:
                    info = antigravity_launches(self.server).get(job['launch_id']) or {}
                    if (info.get('worktree_deploy_source') or info.get('main_readonly')) and info.get('project_id'):
                        job['project_id'] = info['project_id']
        self.send_json(200, {'job': job})

    def handle_antigravity_sidecar_complete(self):
        try:
            payload = self.read_plugin_json()
            job_id = payload.get('job_id')
            if not isinstance(job_id, str) or not job_id:
                raise ValueError('job_id')
        except PermissionError:
            self.send_error(403)
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200]})
            return
        ok = bool(payload.get('ok'))
        stdout = payload.get('stdout') if isinstance(payload.get('stdout'), str) else ''
        stderr = payload.get('stderr') if isinstance(payload.get('stderr'), str) else ''
        conv_id = payload.get('conversation_id') if isinstance(payload.get('conversation_id'), str) else None

        sidecar = antigravity_sidecar(self.server)
        result = {
            'ok': ok,
            'returncode': payload.get('returncode'),
            'unsupported_send_model': bool(payload.get('unsupported_send_model')),
            'stdout': stdout[:4000],
            'stderr': stderr[:4000],
            'conversation_id': conv_id,
        }
        job = sidecar.complete(job_id, result, notify=False)
        if job is None:
            self.send_json(200, {'ok': True, 'unknown': True})
            return

        launch_id = job.get('launch_id') if job['kind'] == 'new_conversation' else None
        try:
            if launch_id:
                from tatai.web.routes import _notify_board_changed

                with self.server.lock:
                    previous_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
            apply_antigravity_job_result(self.server, job, result)
            if launch_id:
                with self.server.lock:
                    launch_info = dict(antigravity_launches(self.server).get(launch_id) or {})
                sid = launch_info.get('session_id')
                if sid:
                    notified = finish_antigravity_launch(self.server, launch_id, sid=sid)
                    if sid != previous_sid and not notified:
                        _notify_board_changed(self.server)
                elif not result['ok'] and result.get('returncode') != 124:
                    finish_antigravity_launch(self.server, launch_id, error=stderr or '启动 Antigravity 会话失败')
        finally:
            sidecar.notify_done(job_id)
        self.send_json(200, {'ok': True})

    def handle_create_antigravity_session(self, payload, *, launch=None):
        """Start a brand-new Antigravity session via App Sidecar (`agentapi`) or Turbo CLI (`agy -p`)."""
        from tatai.web.routes import _notify_board_changed, _with_session_summary

        from tatai.web.handlers.followups import classify_handler_input, record_verified_input
        classification = classify_handler_input(self, payload, scheduled=_scheduled_launch.get())
        respond = launch.respond if launch else self.send_json
        requested_transport = payload.get('antigravity_transport')
        if requested_transport not in (None, '', 'app', 'cli'):
            respond(400, {'error': '不支持的 Antigravity 执行通道'})
            return
        transport_mode = requested_transport or get_antigravity_transport_mode()
        prompt = payload.get('prompt')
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
        try:
            topic_patch = extract_launch_topic_patch(payload)
        except ValueError as exc:
            respond(400, {'error': str(exc)[:200]})
            return
        model = payload.get('model') or None
        if isinstance(model, str):
            model = model.strip() or None
        if transport_mode == 'app':
            effort = None
            try:
                cli_turn_runner.validate_model_effort('antigravity', model, None)
            except ValueError:
                respond(400, {'error': '不支持的模型名称'})
                return
        else:
            effort = payload.get('effort') or None
            try:
                cli_turn_runner.validate_model_effort('antigravity', model, effort)
            except ValueError:
                respond(400, {'error': '不支持的模型或思考深度'})
                return
        if payload.get('chat') is True:
            root = chat_folder()
        elif payload.get('folderPath') is not None:
            folder, new_name = payload.get('folderPath'), payload.get('newFolder')
            if folder_picker.inside_home(folder) is None:
                respond(400, {'error': '请选择个人目录下的文件夹'})
                return
            try:
                root = folder_picker.target_folder(folder, new_name)
            except (ValueError, OSError) as exc:
                respond(400, {'error': str(exc)[:200]})
                return
        else:
            root = payload.get('projectId')
            if not isinstance(root, str) or folder_picker.inside_home(root) is None or not os.path.isdir(root):
                respond(400, {'error': '请选择有效的项目文件夹'})
                return
            root = os.path.realpath(root)
        launch_id = launch.reservation_id if launch else str(uuid.uuid4())
        launch_req_id = 'launch_' + launch_id.replace('-', '')

        def respond_created(sid):
            if sid:
                record_verified_input(self.server, classification, sid, prompt, dedupe_key=f'thread:{sid}')
            body = {
                'threadId': sid, 'hostId': 'antigravity', 'pending': sid is None, 'launchId': launch_id,
            }
            if payload.get('_resolved_dispatch_source'):
                body['dispatch_source'] = enrich_dispatch_source(self.server, payload['_resolved_dispatch_source'])
            respond(201, body if launch else _with_session_summary(self, body))

        title = (prompt or '查看图片').splitlines()[0][:120]
        record = None
        if launch:
            root = launch.prepare(root, 'antigravity', title, channel=transport_mode)
            if root is None:
                return
            record = launch.record
        readonly = bool(launch and launch.main_readonly)
        launch_binding = {'worktree_reservation_id': launch_id} if launch and (record or launch.waiter) else {}
        if readonly:
            launch_binding['main_readonly'] = True
        if launch and launch.deployment:
            launch_binding['worktree_deploy_source'] = launch.deployment[0]
        if transport_mode == 'app':
            deployment = launch and launch.deployment
            needs_project = bool(record or deployment or readonly)
            project_id = resolve_project_id_for_cwd(record['repo_root'] if record else root) if needs_project else None
            if needs_project and not project_id:
                raise WorktreeRequestError('Antigravity 桌面端未找到主仓的已注册项目', 409)
            try:
                output_carrier = normalize_output_carrier(payload.get('output_carrier'))
                paths = adopt_draft_images(images, launch_id)
                prefix = f'请在工作目录 {root} 下处理以下任务：\n\n' if root and root != chat_folder() else ''
                context_block, _ = build_referenced_sessions_context(self.server, resolved_refs)
                question = append_referenced_sessions_prompt(image_prompt(prompt, paths, tool='read_file'), context_block)
                if question and should_append_board_guidance(output_carrier):
                    question = with_visual_guidance(question, host='antigravity', model=model, output_carrier=output_carrier)
                    question = with_reply_style(question, output_carrier=output_carrier)
                raw_prompt = prefix + question
                raw_prompt = antigravity_worktree_prompt(raw_prompt, record, board=self.server)
                if readonly:
                    raw_prompt = main_readonly_prompt(raw_prompt)
                envelope = antigravity_queue.delivery_text(raw_prompt, request_id=launch_req_id)
                excluded_conv_ids = excluded_launch_conv_ids(launch_id=launch_id, texts=(envelope, prompt))
                sidecar = antigravity_sidecar(self.server)
                direct = direct_bridge_available()
                connected = True if direct else sidecar.is_connected()
                with self.server.lock:
                    launch_entry = {
                        'session_id': None,
                        'cwd': root,
                        'images': [str(p) for p in paths],
                        'created_at': time.time(),
                        'title': title,
                        'prompt': prompt,
                        'launch_req_id': launch_req_id,
                        'human_input_classification': classification,
                        'transport': 'app_sidecar',
                        'excluded_conv_ids': excluded_conv_ids,
                        **({'project_id': project_id} if deployment or readonly else {}),
                        **({'topic_meta': topic_patch} if topic_patch else {}),
                        **launch_binding,
                    }
                    if payload.get('_resolved_dispatch_source'):
                        launch_entry['dispatch_source'] = copy.deepcopy(payload['_resolved_dispatch_source'])
                    if model:
                        launch_entry['model'] = model
                    antigravity_launches(self.server)[launch_id] = launch_entry
                hook_protocol.register_dispatch_intent(
                    self.server, request_id=launch_req_id, raw_text=prompt, delivered_prompt=envelope,
                    input_kind=classification.input_kind, source=classification.source, provider='antigravity', has_images=bool(paths),
                    quote_present=bool(resolved_refs),
                    preserve_classification=True,
                )
                sidecar.register_launch_request(launch_req_id, launch_id)
                safe_app_title = antigravity_app_sidecar.sanitize_title(title)
                if direct:
                    result = run_direct_agentapi_job(
                        {
                            'job_id': 'direct_' + launch_id[:8],
                            'kind': 'new_conversation',
                            'prompt': envelope,
                            'model': model,
                            **({'title': safe_app_title} if safe_app_title else {}),
                            'cwd': record['repo_root'] if record else root,
                            **({'project_id': project_id} if project_id else {}),
                            'launch_id': launch_id,
                            'launch_req_id': launch_req_id,
                            'exclude_ids': sorted(excluded_conv_ids),
                        },
                        timeout=SIDECAR_NEW_TIMEOUT,
                    )
                    done = True
                else:
                    job = sidecar.enqueue(
                        'new_conversation',
                        prompt=envelope,
                        model=model,
                        title=safe_app_title,
                        launch_id=launch_id,
                        launch_req_id=launch_req_id,
                        exclude_ids=sorted(excluded_conv_ids),
                    )
                    if not connected:
                        wake_antigravity_app()
                    done, result, _claimed = sidecar.wait_result(job['job_id'], timeout=SIDECAR_NEW_TIMEOUT)
                if not done:
                    if sidecar.cancel_unclaimed(job['job_id']):
                        sidecar.remove_launch_request(launch_req_id)
                        with self.server.lock:
                            antigravity_launches(self.server).pop(launch_id, None)
                        respond(503, {
                            'error': (
                                'Antigravity 桌面桥接未连接：请打开 Antigravity 桌面端，在左侧 Automations 面板启用「'
                                + identity.ANTIGRAVITY_SIDECAR_TITLE + '」后再新建会话。'
                            ),
                        })
                        return
                elif not result.get('ok'):
                    # Even if agentapi timed out (rc=124), Antigravity may have already started
                    # the conversation and bound it via hook; avoid returning 503 and prompting a duplicate retry.
                    with self.server.lock:
                        bound_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
                    if not bound_sid and result.get('returncode') == 124:
                        for _ in range(16):
                            time.sleep(0.05)
                            with self.server.lock:
                                bound_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
                            if bound_sid:
                                break
                    if bound_sid:
                        respond_created(bound_sid)
                        return
                    if launch_binding and result.get('returncode') == 124:
                        respond_created(None)
                        return
                    sidecar.remove_launch_request(launch_req_id)
                    with self.server.lock:
                        antigravity_launches(self.server).pop(launch_id, None)
                    err = (result.get('stderr') or result.get('stdout') or 'agentapi error').strip()[:240]
                    respond(503, {'error': 'Antigravity 创建会话失败：' + err})
                    return
                else:
                    with self.server.lock:
                        bound_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
                    conv_id = result.get('conversation_id')
                    if not bound_sid and isinstance(conv_id, str) and UUID_TEXT.fullmatch(conv_id.lower()):
                        bound_sid = _bind_antigravity_app_launch(
                            self.server, launch_id, conv_id.lower(), authoritative=False,
                        )
                    if not bound_sid:
                        for _ in range(12):
                            time.sleep(0.05)
                            with self.server.lock:
                                bound_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
                            if bound_sid:
                                break
                    if bound_sid:
                        respond_created(bound_sid)
                        return
            except (RuntimeError, ValueError, OSError) as exc:
                respond(503, {'error': str(exc)[:300] or '启动 Antigravity 会话失败'})
                return
            with self.server.lock:
                bound_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
            respond_created(bound_sid)
            return

        try:
            output_carrier = normalize_output_carrier(payload.get('output_carrier'))
            paths = adopt_draft_images(images, launch_id)
            extra_dirs = [tatai.paths.UPLOADS_DIR / launch_id] if paths else []
            context_block, _ = build_referenced_sessions_context(self.server, resolved_refs)
            question = append_referenced_sessions_prompt(image_prompt(prompt, paths, tool='read_file'), context_block)
            if question and should_append_board_guidance(output_carrier):
                question = with_visual_guidance(question, host='antigravity', model=model, output_carrier=output_carrier)
                question = with_reply_style(question, output_carrier=output_carrier)
            full_prompt = worktree_deploy_prompt(question, record, board=self.server)
            if readonly:
                full_prompt = main_readonly_prompt(full_prompt)
            full_prompt = antigravity_queue.delivery_text(full_prompt, request_id=launch_req_id)
            turn_id = f'agy-new-{launch_id[:8]}'

            def readonly_denial(_sid, _native, tool, tool_input):
                return evaluate_main_readonly_guard(tool, tool_input, repo_root=root)['reason']

            def _bind_new_agy(native_id, active_runner):
                if not isinstance(native_id, str) or native_id.lower() == launch_id.lower():
                    return
                native_id = native_id.lower()
                sid = session_hosts.register('antigravity', native_id, root)
                now = time.time()
                with self.server.lock:
                    active_runner.root_session_id = sid
                    prev_launch = antigravity_launches(self.server).get(launch_id) or {}
                    antigravity_launches(self.server)[launch_id] = {
                        **prev_launch,
                        'session_id': sid,
                        'bound_authoritative': True,
                        'cwd': root,
                        'images': [str(p) for p in paths],
                        'created_at': prev_launch.get('created_at') or now,
                    }
                    existing = self.server.sessions.get(sid) or {}
                    self.server.sessions[sid] = {
                        **existing,
                        'session_id': sid,
                        'provider': 'antigravity',
                        'native_session_id': native_id,
                        'title': existing.get('title') or title,
                        'cwd': root,
                        'project_name': Path(root).name if root else '本地任务',
                        'created_at': existing.get('created_at') or now,
                        'updated_at': now,
                        'last_activity_at': now,
                        'prompt_at': existing.get('prompt_at') or now,
                        'turn_started_at': existing.get('turn_started_at') or now,
                        'turn_id': turn_id,
                        'launch_id': launch_id,
                        'status': 'running',
                        'status_pending': False,
                        'created_by_board': True,
                        'observed_by_board': True,
                        'origin': 'board',
                        'endpoint': 'antigravity_cli',
                        **({'main_readonly': True} if readonly else {}),
                        **({'model': model} if model else {}),
                        **({'effort': effort} if effort else {}),
                    }
                    self.server.sessions[sid].pop('completed_at', None)
                    self.server.followups[sid] = {
                        'provider': 'antigravity',
                        'status': 'running',
                        'error': None,
                        'approval': None,
                        'updated_at': now,
                        'submitted_at': now,
                        'original_prompt': prompt,
                        'bridge': active_runner,
                    }
                    persist_observed(self.server)
                record_verified_input(self.server, classification, sid, prompt,
                                      dedupe_key=f'thread:{sid}', turn_id=turn_id)
                if topic_patch:
                    try:
                        set_session_topic(self.server, sid, topic_patch, require_existing=False)
                    except (OSError, ValueError):
                        pass
                try:
                    set_session_dispatch_source(self.server, sid, payload.get('_resolved_dispatch_source'))
                except (OSError, ValueError):
                    pass
                if not finish_antigravity_launch(self.server, launch_id, sid=sid):
                    _notify_board_changed(self.server)

            env = cli_turn_runner.clean_cli_env(provider='antigravity', launch_id=launch_id,
                                               data_dir=tatai.paths.DATA_DIR, port=tatai.paths.PORT)
            if _use_legacy_agy_cli():
                cmd = cli_turn_runner.build_antigravity_command(
                    root,
                    full_prompt,
                    mode='new',
                    model=model,
                    effort=effort,
                    extra_dirs=extra_dirs,
                    data_dir=tatai.paths.DATA_DIR,
                )
                runner = cli_turn_runner.CliTurnRunner(
                    'antigravity',
                    root_session_id=None,
                    cwd=root,
                    command=cmd,
                    env=env,
                    clean_prompt=prompt,
                    turn_id=turn_id,
                    data_dir=tatai.paths.DATA_DIR,
                    on_change=self.server.update_followup,
                    on_session_id=_bind_new_agy,
                    read_only=readonly,
                )
            else:
                perms = board_permissions(self.server)
                approvals = board_approvals(self.server)
                acp_tier = TIER_ASK if readonly else perms.effective_tier_for('antigravity_cli')
                runner = agy_acp.AcpTurnRunner(
                    root_session_id=None,
                    cwd=root,
                    prompt=full_prompt,
                    tier=acp_tier,
                    model=model,
                    effort=effort,
                    extra_dirs=extra_dirs,
                    env=env,
                    turn_id=turn_id,
                    data_dir=tatai.paths.DATA_DIR,
                    store=approvals,
                    endpoint='antigravity_cli',
                    ticket_ttl=perms.ttl_for('antigravity_cli'),
                    on_change=self.server.update_followup,
                    on_session_id=_bind_new_agy,
                    clean_prompt=prompt,
                    read_only=readonly,
                    read_only_tool_denial=readonly_denial if readonly else None,
                )
            with self.server.lock:
                antigravity_launches(self.server)[launch_id] = {
                    'session_id': None,
                    'cwd': root,
                    'images': [str(p) for p in paths],
                    'created_at': time.time(),
                    'runner': runner,
                    **launch_binding,
                }
            hook_protocol.register_dispatch_intent(
                self.server, request_id=launch_req_id, raw_text=prompt, delivered_prompt=full_prompt,
                input_kind=classification.input_kind, source=classification.source, provider='antigravity', has_images=bool(paths),
                quote_present=bool(resolved_refs),
                preserve_classification=True,
            )
            runner.start()
            runner.session_ready.wait(timeout=2.5)
            if launch_binding and not runner.native_session_id and runner.session_ready.is_set():
                raise RuntimeError(getattr(runner, 'stream_error', None) or 'Antigravity 未返回会话 ID')
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            with self.server.lock:
                antigravity_launches(self.server).pop(launch_id, None)
            respond(503, {'error': str(exc)[:300] or '启动 Antigravity 会话失败'})
            return
        with self.server.lock:
            bound_sid = (antigravity_launches(self.server).get(launch_id) or {}).get('session_id')
        respond_created(bound_sid)

    def handle_antigravity_stop(self, session_id):
        """Stop an active board `agy -p` runner immediately, or signal a native Desktop App turn via hook."""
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
                antigravity_stops(self.server).pop(session_id, None)
            self.server.bump_event_seq()
            self.send_json(200, {'ok': True, 'canceled': True, 'notice': '已取消停止请求。'})
            return
        force = payload.get('force') is True
        native_id = None
        with antigravity_desktop_dispatch_lock(session_id), self.server.lock:
            task = self.server.sessions.get(session_id)
            if not task:
                self.send_json(404, {'error': '任务未被看板收录'})
                return
            if cli_restart_resume.has_pending_cli_restart_resume(self.server, session_id):
                expected = payload.get('turn_id')
                if isinstance(expected, str) and expected and task.get('turn_id') and expected != task['turn_id']:
                    self.send_json(409, {'error': '任务轮次已变化，请刷新看板后重试'})
                    return
                if cli_restart_resume.stop_pending_cli_restart_resume(self.server, session_id):
                    persist_observed(self.server)
                    self.server.bump_event_seq()
                    self.send_json(200, {'ok': True, 'status': 'stopped', 'notice': '已取消本轮重启续跑。'})
                    return
            antigravity_desktop_takeovers(self.server).pop(session_id, None)
            native_id = task.get('native_session_id') or session_id
            followup = self.server.followups.get(session_id)
            runner = followup.get('bridge') if followup and followup.get('status') in {'starting', 'running'} else None
            stop_req_id = followup.get('client_request_id') if followup else None
            if _is_cli_runner(runner):
                cli_restart_resume.clear_inflight_cli_turn(self.server, session_id, request_id=stop_req_id)
                antigravity_waits(self.server).drop_session(session_id, {'question'})
                runner.interrupt()
                if stop_req_id:
                    followup_outbox.sync_from_followup(session_id, stop_req_id, status='failed', stopped=True)
                self.send_json(202, {'ok': True, 'status': 'stopping', 'notice': '已立即终止当前 Antigravity CLI 任务。'})
                return
            if (followup and followup.get('transport') == 'app_sidecar'
                    and followup.get('status') in {'starting', 'waiting_relay'}
                    and antigravity_sidecar(self.server).cancel_unclaimed(followup.get('sidecar_job_id'))):
                self.server.update_followup(session_id, status='failed', stopped=True, error='这条追问已在看板上停止，没有执行完')
                self.send_json(202, {'ok': True, 'status': 'stopping', 'notice': '已停止尚未投递的 Antigravity 追问。'})
                return
            if force:
                cli_restart_resume.clear_inflight_cli_turn(self.server, session_id)
                now = time.time()
                antigravity_stops(self.server).pop(session_id, None)
                waits = antigravity_waits(self.server)
                for ticket in waits.pending(session_id, 'question'):
                    waits.resolve(
                        session_id,
                        'question',
                        ticket['id'],
                        {'__hook_output__': antigravity_queue.deny_tool_output(CLAUDE_STOP_REASON)},
                    )
                waits.drop_session(session_id, {'permission', 'standby'})
                started = task.pop('turn_started_at', None)
                if isinstance(started, (int, float)):
                    task['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                task.pop('current_turn_tokens', None)
                task.pop('current_turn_usage', None)
                task.pop('desktop_awaiting_question', None)
                task.pop('_mid_turn_request_id', None)
                task.update(status='completed', status_pending=False, last_event='board_stopped',
                            updated_at=now, completed_at=now)
                if followup and followup.get('status') in {'starting', 'running', 'waiting_relay', 'needs_approval'}:
                    followup.update(status='failed', stopped=True, error='这条追问已在看板上强制结束', updated_at=now)
                    if stop_req_id:
                        followup_outbox.sync_from_followup(session_id, stop_req_id, status='failed', stopped=True)
                has_queued = bool(pending_cli_followups(self.server).get(session_id))
            else:
                if task.get('status') != 'running' and not (
                    followup and followup.get('transport') == 'app_sidecar'
                    and followup.get('status') in {'starting', 'waiting_relay'}
                ):
                    self.send_json(409, {'error': '当前没有正在执行的任务'})
                    return
                stops = antigravity_stops(self.server)
                if session_id not in stops:
                    stops[session_id] = time.time()
        if force:
            cancel_antigravity_invocation(native_id)
            persist_observed(self.server)
            self.server.bump_event_seq()
            if has_queued:
                dispatch_ready_cli_followups(self.server)
            self.send_json(200, {
                'ok': True,
                'status': 'stopped',
                'notice': '已在看板结束当前轮次；可直接在下方发送新消息继续。',
            })
            return
        canceled_remote = cancel_antigravity_invocation(native_id)
        self.server.bump_event_seq()
        if canceled_remote:
            self.send_json(202, {
                'ok': True,
                'status': 'stopping',
                'canceled_remote': True,
                'notice': '已向 Antigravity 桌面端发送立即中止指令，正在结束当前步骤…',
            })
            return
        self.send_json(202, {'ok': True, 'status': 'stopping',
                             'notice': '已请求停止：Antigravity 桌面会话做完当前这一步就会停下。'})

    def handle_antigravity_settings(self, session_id):
        """Confirmation plus Antigravity standby/away/remote_allow options."""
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
            headless = antigravity_is_headless(self.server, session_id) if known else False
        if not known:
            self.send_json(404, {'error': '任务未被看板收录'})
            return
        if 'remote_allow' in payload and not self.from_local_browser():
            self.send_json(403, {'error': 'forbidden', 'message': '仅允许在本机浏览器中修改远端免确认设置'})
            return
        try:
            prefs = antigravity_prefs(self.server).update(
                session_id, {k: payload[k] for k in ('standby_minutes', 'away', 'remote_allow') if k in payload},
                headless=headless)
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
            waits = antigravity_waits(self.server)
            had_standby = bool(waits.pending(session_id, 'standby'))
            waits.drop_session(session_id, {'standby'})
            if had_standby:
                with self.server.lock:
                    task = self.server.sessions.get(session_id)
                    if task:
                        task.pop('standby_until', None)
                        task['standby_closed_at'] = time.time()
        if not prefs['away']:
            antigravity_waits(self.server).drop_session(session_id, {'permission', 'question'})
        self.send_json(200, {'enabled': read_enabled(session_id), **prefs,
                             'antigravity': True, 'headless': headless, 'local': self.from_local_browser()})

    def antigravity_public_followup(self, session_id, public):
        """Overlay live queue notices on the Antigravity follow-up state."""
        if public and public.get('status') == 'waiting_session':
            public = dict(public)
            if public.get('transport') == 'app_sidecar':
                public['notice'] = public.get('notice') or '已排队：Antigravity 当前这一轮结束时自动在桌面端原会话继续。'
            else:
                public['notice'] = public.get('notice') or '已排队：Antigravity 当前这一轮结束时立即通过 CLI 自动接力执行。'
        return public

    def handle_antigravity_followup(self, session_id):
        self._handle_cli_host_followup(session_id, 'antigravity')

    def handle_antigravity_approval(self, session_id):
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
            with (paths.DATA_DIR / 'antigravity-remote-decisions.log').open('a', encoding='utf-8') as out:
                out.write(json.dumps({'at': time.time(), 'session_id': session_id, 'decision': decision,
                                      'tool': tool, 'via': via, 'result': result}, ensure_ascii=False) + '\n')

        waits = antigravity_waits(self.server)
        pending = waits.pending(session_id, 'permission')
        ticket = next((t for t in pending if t['id'] == wanted), None) or (pending[0] if pending else None)
        if not ticket:
            audit('no_pending')
            self.send_json(409, {'error': '当前没有待处理的批准请求（可能已回到 Antigravity 处理）'})
            return
        tool = ticket['detail'].get('tool_name')
        if decision == 'accept' and via == 'remote' and not antigravity_prefs(self.server).get(session_id)['remote_allow']:
            audit('remote_locked', tool)
            self.send_json(403, {'error': '远程放行未开启：只能拒绝。如需远程放行，请先为该会话开启"允许远程放行"'})
            return
        if not waits.resolve(session_id, 'permission', ticket['id'], 'allow' if decision == 'accept' else 'deny'):
            audit('gone', tool)
            self.send_json(409, {'error': '批准请求已处理或已过期'})
            return
        audit('ok', tool)
        self.send_json(200, {'ok': True})

    def _resolve_review_guard_context(self, event, *session_ids):
        """Return `{'cwd': ..., 'scope_paths': ...}` if a hook belongs to an active review worker or its subagent."""
        if not isinstance(event, dict):
            return None
        candidates = []
        seen = set()
        for raw in (*session_ids, event.get('root_board_sid'), event.get('root_session_id'), event.get('session_id')):
            if isinstance(raw, str) and raw and raw not in seen:
                seen.add(raw)
                candidates.append(raw)
        candidate_set = set(candidates)

        launches = antigravity_launches(self.server)
        launch_id = event.get('launch_id')
        launch_info = launches.get(launch_id) if launch_id else None
        if not isinstance(launch_info, dict):
            launch_info = None
        if launch_info is None and candidate_set:
            launch_info = next(
                (
                    item for item in list(launches.values())
                    if isinstance(item, dict)
                    and item.get('session_id') in candidate_set
                    and (item.get('team_root_session_id') or item.get('team_action_mode'))
                ),
                None,
            )

        raw_mode = event.get('team_action_mode') or (launch_info.get('team_action_mode') if launch_info else None)
        explicit_mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else None

        scope_paths = event.get('team_review_scope') or (launch_info.get('team_review_scope') if launch_info else None)
        cwd = event.get('worktree_cwd') or event.get('cwd') or (launch_info.get('cwd') if launch_info else None)
        if not cwd:
            sessions = getattr(self.server, 'sessions', None) or {}
            for cand in candidates:
                task = sessions.get(cand)
                if isinstance(task, dict) and task.get('cwd'):
                    cwd = task['cwd']
                    break

        if explicit_mode == 'review':
            return {'cwd': cwd, 'scope_paths': scope_paths}
        if explicit_mode is not None:
            return None

        prefetched_bound = event.get('_prefetched_bound_team')
        if (isinstance(prefetched_bound, tuple) and len(prefetched_bound) == 3
                and candidate_set <= prefetched_bound[0]):
            bound_team_root, bound_team = prefetched_bound[1], prefetched_bound[2]
            if not bound_team_root or not isinstance(bound_team, dict):
                return None
        else:
            bound_team_root = None
            for cand in candidates:
                bound_team_root = _teams.root_for_worker_session(cand)
                if bound_team_root:
                    break
            if not bound_team_root:
                return None
            bound_team = _teams.get_team_session(bound_team_root) or {}
            if not isinstance(bound_team, dict):
                return None

        active_roles = (bound_team.get('state') or {}).get('active_roles')
        if active_roles is None:
            active_roles = bound_team.get('active_roles')
        matched_active_slot = False
        for slot in (active_roles or ()):
            if not isinstance(slot, dict) or slot.get('worker_sid') not in candidate_set:
                continue
            matched_active_slot = True
            slot_mode = str(slot.get('action_mode') or '').strip().lower()
            slot_role_id = str(slot.get('role_id') or '')
            if slot_mode == 'review' or (not slot_mode and '#review' in slot_role_id):
                return {
                    'cwd': cwd,
                    'scope_paths': scope_paths or slot.get('scope_paths'),
                }
        if matched_active_slot:
            return None

        for role_key, worker in (bound_team.get('workers') or {}).items():
            if not isinstance(worker, dict) or worker.get('worker_session_id') not in candidate_set:
                continue
            eff_role_id = str(worker.get('role_id') or role_key or '')
            if '#review' in eff_role_id:
                return {'cwd': cwd, 'scope_paths': scope_paths}
        return None

    def _desktop_orchestration_tool_decision(self, event, *fallback_sids):
        if not isinstance(event, dict) or event.get('hook_event_name') != 'PreToolUse':
            return None
        if not _is_desktop_orchestration_tool(event.get('tool_name')):
            return None
        from tatai.core.orchestration import desktop_auth
        tool_input = event.get('tool_input') if isinstance(event.get('tool_input'), dict) else {}
        action = tool_input.get('action', '')
        candidates = []
        for cid in (event.get('native_session_id'), event.get('conversation_id'),
                    event.get('session_id'), *fallback_sids):
            if isinstance(cid, str) and cid.strip() and cid.strip() not in candidates:
                candidates.append(cid.strip())
        last_reason = '仅限多 Agent 编排活跃会话使用'
        for cid in candidates:
            allowed, ticket, reason = desktop_auth.mint_call_ticket(cid, action=action)
            if allowed and ticket:
                return _with_tool_overwrite(antigravity_queue.allow_tool_output(), {'_tower_call_id': ticket})
            last_reason = reason or last_reason
            if reason and reason != '仅限多 Agent 编排活跃会话使用':
                return antigravity_queue.deny_tool_output(last_reason)
        return antigravity_queue.deny_tool_output(last_reason)

    def _review_tool_denial(self, event, *session_ids):
        if not isinstance(event, dict) or event.get('hook_event_name') != 'PreToolUse':
            return None
        ctx = self._resolve_review_guard_context(event, *session_ids)
        if ctx is None:
            return None
        verdict = review_guard.evaluate_review_tool_call(
            event.get('tool_name'),
            event.get('tool_input'),
            cwd=ctx.get('cwd'),
            scope_paths=ctx.get('scope_paths'),
        )
        if not verdict.get('allow'):
            _set_worktree_audit_source(event, 'review_guard')
            return antigravity_queue.deny_tool_output(verdict['reason'])
        return None

    def _worktree_tool_denial(self, event, *session_ids):
        if event['hook_event_name'] != 'PreToolUse':
            return None
        root = event.get('root_session_id') or next((sid for sid in session_ids if sid), None) or event['session_id']
        if is_operator_worktree_exempt(
            self.server, root, *session_ids, event.get('session_id'), event.get('root_board_sid'),
            launch_id=event.get('launch_id'), native_id=event.get('native_session_id'),
        ):
            return None
        diagnostic = event.get('_worktree_overwrite_diagnostic')
        if diagnostic is not None:
            event['_worktree_overwrite_audit'] = {
                'session_id': root,
                'native_session_id': event.get('native_session_id'),
                'hook_parent_pid': event.get('hook_parent_pid'),
                **diagnostic,
                '_tool_name': event.get('tool_name') or '',
                '_command_preview': sanitize_audit_command_preview(event.get('tool_input')),
            }
        verdict = check_worktree_deploy_guard(
            self.server, root, event.get('tool_name'), event.get('tool_input'),
            launch_id=event.get('launch_id'), native_id=event.get('native_session_id'),
            related_session_ids=(*session_ids, event.get('session_id'), event.get('root_board_sid')),
        )
        if verdict:
            _set_worktree_audit_source(event, 'worktree_deploy_guard')
            return antigravity_queue.deny_tool_output(verdict['reason'])
        if event.get('cli_runner'):
            return None
        record = event.get('worktree_record') if 'worktree_record' in event else bound_worktree(
            self.server, *session_ids, event.get('session_id'), event.get('root_session_id'),
            launch_id=event.get('launch_id'), native_id=event.get('native_session_id'), include_inactive=True,
        )
        if (record and record['worktree_path'] != record['repo_root']
                and not self._antigravity_worktree_released(record, root)):
            verdict = evaluate_antigravity_tool_call(
                event.get('tool_name'), event.get('tool_input'),
                repo_root=record['repo_root'], worktree_path=record['worktree_path'],
                supports_overwrite=event.get('_worktree_supports_overwrite', False),
            )
            if not verdict['allow']:
                _set_worktree_audit_source(event, 'worktree_tool_guard')
                return antigravity_queue.deny_tool_output(verdict['reason'])
            if overwrite := verdict.get('overwrite'):
                event['_worktree_overwrite'] = overwrite
        return None

    def _antigravity_worktree_released(self, record, sid):
        if record['status'] != 'cleaned':
            return False
        with self.server.lock:
            task = self.server.sessions.get(sid) or {}
            return task.get('cwd') == record['repo_root']

    def handle_antigravity_hook(self):
        from tatai.core.board import remove_session_row
        try:
            import antigravity_hook_dispatch
            raw = self.read_plugin_json()
            event = antigravity_hook_dispatch.normalize(
                raw,
                gemini_home=antigravity_sessions.GEMINI_HOME,
            )
            # Preserve the original isolation claim even if legacy activity handling remaps it.
            event['_desktop_isolated_background'] = bool(event.get('isolated_background'))
            sid = event['session_id']
            if event.get('isolated_foreign_root'):
                _prefetch_worktree_overwrite_support(event)
                with self.server.lock:
                    output, wait, _, _ = self.antigravity_decide(event)
                _log_worktree_overwrite_outcome(event.get('_worktree_overwrite_audit'), output)
                if event.get('_persist_excluded'):
                    persist_observed(self.server)
                self.send_json(200, {'output': output, 'wait': wait, 'session_id': sid})
                return
            if validate_hook_runner_claims(self.server, 'antigravity', event) and 'transcriptPath' in raw:
                event['isolated_background'] = antigravity_hook_dispatch.is_isolated_or_ephemeral_transcript(
                    dict(raw, launchId=event.get('launch_id'), cliRunner=event.get('cli_runner')),
                    event['native_session_id'], gemini_home=antigravity_sessions.GEMINI_HOME,
                )
            _prefetch_worktree_overwrite_support(event)
            if event.get('last_assistant_message'):
                event['last_assistant_message'] = goal_anchor.strip_goal_snapshots(event['last_assistant_message'])
            native_id = event.get('native_session_id')
            launch_id = event.get('launch_id')
            found_req_id = None
            if not launch_id and not event.get('cli_runner'):
                if event.get('raw_last_user_input'):
                    _, found_req_id = antigravity_sessions.extract_board_followup(event['raw_last_user_input'])
                if not found_req_id and not event.get('transcript_path'):
                    home = antigravity_sessions.GEMINI_HOME
                    path = antigravity_sessions.find_transcript(native_id, gemini_home=home)
                    if path is not None:
                        event['transcript_path'] = antigravity_hook_dispatch.transcript_path(
                            {'transcriptPath': str(path)}, native_id, gemini_home=home,
                        )
            # The cached parent index also covers hooks that arrive before the transcript.
            root_native_id, agent_name = antigravity_sessions.subagent_parent_info(native_id)
            if root_native_id or (event.get('transcript_path')
                                  and antigravity_sessions.is_subagent_transcript(event['transcript_path'])):
                name = event['hook_event_name']
                default_out = antigravity_queue.allow_tool_output() if name == 'PreToolUse' else (
                    antigravity_queue.allow_stop_output() if name == 'Stop' else {})
                parent_changed = False
                with self.server.lock:
                    self.server.excluded_sessions.add(sid)
                    remove_session_row(self.server.sessions, sid, reason='antigravity_subagent_hook', source='web.handlers.antigravity.handle_antigravity_hook', excluded=True)
                    self.server.followups.pop(sid, None)
                    if root_native_id and not antigravity_sessions._is_monitor_agent(agent_name):
                        parent_sid = session_hosts.canonical('antigravity', root_native_id)
                        parent_task = self.server.sessions.get(parent_sid)
                        if parent_task is None:
                            mapped_root = cli_continuations.root_for_child(parent_sid, 'antigravity')
                            if mapped_root:
                                parent_task = self.server.sessions.get(mapped_root)
                        if parent_task is not None and parent_task.get('status') == 'running':
                            parent_changed = _record_antigravity_subagent_hook(
                                parent_task, native_id, agent_name, event
                            )
                if parent_changed:
                    _notify_antigravity_events(self.server)
                event['subagent'] = True
                mapped_root = None
                if root_native_id:
                    parent_sid = session_hosts.canonical('antigravity', root_native_id)
                    event['root_board_sid'] = parent_sid
                    mapped_root = cli_continuations.root_for_child(parent_sid, 'antigravity') or parent_sid
                orch_decision = self._desktop_orchestration_tool_decision(event)
                if orch_decision is not None:
                    default_out = orch_decision
                else:
                    default_out = (
                        self._worktree_tool_denial(event, mapped_root)
                        or self._review_tool_denial(event, mapped_root)
                        or default_out
                    )
                    default_out = _with_tool_overwrite(default_out, event.get('_worktree_overwrite'))
                policy = hook_bridge.request_policy(self.server, event)
                output = hook_bridge.merge_output(event, default_out, policy)
                _log_worktree_overwrite_outcome(event.get('_worktree_overwrite_audit'), output)
                observe_main_deploy_hook(self.server, mapped_root or sid, event, output)
                self.send_json(200, {'output': output, 'wait': None, 'session_id': sid})
                return
            if not launch_id and not event.get('cli_runner'):
                sidecar = antigravity_sidecar(self.server)
                if not found_req_id and event.get('transcript_path'):
                    found_req_id = antigravity_sessions.first_board_request_id(event['transcript_path'])
                matched_launch = (
                    sidecar.lookup_launch_request(found_req_id)
                    or recover_antigravity_launch(self.server, found_req_id)
                ) if found_req_id else None
                if matched_launch:
                    launch_id = matched_launch
                    event['launch_id'] = launch_id
                    if event.get('native_session_id'):
                        bound_sid = _bind_antigravity_app_launch(
                            self.server, launch_id, event['native_session_id'], authoritative=True,
                        )
                        finish_antigravity_launch(self.server, launch_id, sid=bound_sid)
            if launch_id:
                with self.server.lock:
                    launch_info = antigravity_launches(self.server).get(launch_id)
                    launch_runner = launch_info.get('runner') if isinstance(launch_info, dict) else None
                if _is_cli_runner(launch_runner) and event.get('native_session_id'):
                    launch_runner.bind_external_native_id(event['native_session_id'])
            root_sid, is_child = resolve_board_session(
                self.server,
                'antigravity',
                event['session_id'],
                event.get('native_session_id'),
                event.get('root_session_id'),
                event.get('cwd'),
            )
            event['root_board_sid'] = root_sid
            event['is_child_continuation'] = is_child
            is_post_heartbeat = event['hook_event_name'] in {'PostToolUse', 'PostInvocation'}
            if not event.get('cli_runner') and not is_post_heartbeat:
                record = bound_worktree(
                    self.server, sid, root_sid, event.get('root_session_id'),
                    launch_id=launch_id, native_id=native_id, include_inactive=True,
                )
                if record and self._antigravity_worktree_released(record, root_sid):
                    record = None
                event['worktree_record'] = record
                if record:
                    event['worktree_cwd'] = record['worktree_path']
            # Worker history can precede the binding during cold start.
            # Resolve team lookups before entering board.lock so hooks never
            # acquire teams._lock or touch SQLite while holding board.lock.
            bound_in_team_workers = False
            sid_team_root = _teams.root_for_worker_session(sid)
            event['_prefetched_team_root'] = sid_team_root
            if not is_post_heartbeat:
                bound_team_root = sid_team_root or (
                    None if root_sid == sid else _teams.root_for_worker_session(root_sid)
                )
                bound_team = None
                if bound_team_root:
                    bound_team = _teams.get_team_session(bound_team_root) or {}
                    worker_sids = {
                        worker.get('worker_session_id')
                        for worker in (bound_team.get('workers') or {}).values()
                        if isinstance(worker, dict)
                    }
                    bound_in_team_workers = sid in worker_sids or root_sid in worker_sids
                prefetched_cands = frozenset(
                    c for c in (sid, root_sid, event.get('root_session_id')) if isinstance(c, str) and c
                )
                event['_prefetched_bound_team'] = (prefetched_cands, bound_team_root, bound_team)
            delegation = None
            with self.server.lock:
                old_task = self.server.sessions.get(root_sid) or {}
                raw_input = event.get('raw_last_user_input') or ''
                raw_fp = hook_protocol.prompt_fingerprint(raw_input) if raw_input.strip() else None
                old_fp = old_task.get('_last_hook_raw_input_fp')
                old_turn = old_task.get('_desktop_question_turn')
                host_turn = hook_protocol.host_turn_identity(event)
                event['_desktop_new_user_turn'] = bool(event['hook_event_name'] == 'PreInvocation' and (
                    (raw_fp and old_fp and raw_fp != old_fp)
                    or (host_turn and old_turn and host_turn[0] == old_turn[0] and host_turn != old_turn)
                    or old_task.get('status') in {'completed', 'failed', 'stopped'}
                    or (not old_task and raw_fp and event.get('invocation_num') in {None, 1})
                ))
                _correlate_antigravity_app_input(self.server, event, root_sid)
                launches = antigravity_launches(self.server)
                launch_info = launches.get(launch_id) if launch_id else next(
                    (item for item in launches.values()
                     if item.get('session_id') in {sid, root_sid} and item.get('team_root_session_id')), None,
                )
                if launch_info and launch_info.get('team_root_session_id'):
                    if launch_info.get('team_action_mode'):
                        event['team_action_mode'] = launch_info['team_action_mode']
                    if launch_info.get('team_review_scope'):
                        event['team_review_scope'] = launch_info['team_review_scope']
                    if not bound_in_team_workers:
                        event.update(team_root_session_id=launch_info['team_root_session_id'],
                                     team_role_id=launch_info['team_role_id'])
                        if 'team_is_coordinator' in launch_info:
                            event['is_coordinator'] = launch_info['team_is_coordinator']
                        if launch_info.get('team_permission_mode'):
                            event['team_permission_mode'] = launch_info['team_permission_mode']
                        if launch_info.get('team_read_only'):
                            event['team_role_read_only'] = True
                        archive_mode = launch_info.get('team_archive_mode')
                        if archive_mode:
                            event['archive_mode'] = archive_mode
                            if root_sid and not launch_info.get('delegation_notified'):
                                launch_info['delegation_notified'] = True
                                launch_info['delegation_notified_sid'] = None
                                delegation = {
                                    'root_session_id': launch_info['team_root_session_id'],
                                    'role_spec': launch_info.get('team_role_spec'),
                                    'archive_mode': archive_mode,
                                    'team_mode': launch_info.get('team_mode') or 'dynamic',
                                    'model': launch_info.get('model') or event.get('model') or '',
                                    'workspace': launch_info.get('cwd') or event.get('cwd') or '',
                                }
                existing_task = self.server.sessions.get(root_sid) or {}
                if event.get('isolated_background') and (
                    launch_id or launch_info or bound_in_team_workers or event.get('team_root_session_id')
                    or existing_task.get('created_by_board') or existing_task.get('launch_id')
                    or event.get('transcript_path')
                ):
                    event['isolated_background'] = False
                takeover_stop = False
                if event['hook_event_name'] == 'Stop' and not is_child and not event.get('cli_runner'):
                    takeover = active_antigravity_desktop_takeover(self.server, root_sid)
                    takeover_stop = takeover and not (takeover.get('cancel_stop_seen') and takeover.get('dispatched'))
                if takeover_stop:
                    self._record_antigravity_activity_locked(event)
                else:
                    hook_bridge.mark_board_stop(self.server, event, antigravity_stops(self.server))
            if takeover_stop:
                tracker = hook_protocol.desktop_question_tracker(self.server)
                tracker.clear_pending(('antigravity', root_sid))
                tracker.clear_context(('antigravity', root_sid))
                self.send_json(200, {'output': antigravity_queue.allow_stop_output(), 'wait': None,
                                     'session_id': root_sid})
                return
            if delegation is not None and not deploy_parent_for_session(
                self.server, delegation['root_session_id'],
            ):
                try:
                    response = archive_bridge.notify_worker_delegation(
                        root_sid, host='antigravity', harness='app', timeout=0.5, **delegation,
                    )
                except Exception:
                    response = None
                if isinstance(response, dict):
                    with self.server.lock:
                        # A resumed turn may already have superseded this cold-start receipt.
                        if launch_info.get('delegation_notified_sid') is None:
                            launch_info['delegation_response'] = response
                            launch_info['delegation_notified_sid'] = root_sid
            prefetched_title = self._prefetch_antigravity_title(event)
            self._prepare_desktop_question_receipt(event, root_sid)
            reservation = None
            questions = []
            tool_input = event.get('tool_input')
            if (event['hook_event_name'] == 'PreToolUse' and event.get('tool_name') == 'ask_question'
                    and isinstance(tool_input, dict)):
                questions = antigravity_sessions._parse_ask_question_list(tool_input.get('questions'))
                if questions:
                    transcripts = getattr(self.server, 'antigravity_transcripts', {})
                    if not (event.get('transcript_path') or transcripts.get(root_sid)):
                        path = antigravity_sessions.find_transcript(event['native_session_id'])
                        if path is not None:
                            event['transcript_path'] = str(path)
                    with self.server.lock:
                        task = self.server.sessions.get(root_sid) or {}
                        board_driven = _antigravity_board_driven_turn(self.server, event, root_sid, task)
                        if _is_board_owned_antigravity_question(
                            self.server, event, root_sid, task, board_driven=board_driven,
                        ):
                            inflight = hook_protocol.in_flight_question_registry(self.server)
                            reservation = inflight.reserve(root_sid, detail={
                                'step_index': event.get('step_idx'),
                                'canonical_key': hook_protocol.canonical_question_key(questions),
                            })
            try:
                policy = {} if event.get('isolated_background') else hook_bridge.request_policy(self.server, event)
                if (event['hook_event_name'] == 'PreToolUse' and event.get('tool_name') != 'ask_question'
                        and _desktop_native_question_event(event)
                        and (policy.get('block') or policy.get('stop_reason')
                             or hook_protocol.desktop_question_tracker(self.server).get_pending(('antigravity', root_sid)))):
                    if self._recover_desktop_question_receipt(event, root_sid):
                        policy = hook_bridge.request_policy(self.server, event)
                policy_block = bool(policy.get('block') or (
                    event['hook_event_name'] == 'PreToolUse' and policy.get('stop_reason')
                ))
                pretool_block = policy_block and event['hook_event_name'] == 'PreToolUse'
                soft_question = pretool_block and not policy.get('enforced') and questions
                event['_defer_decide_io'] = True
                deploy_suppressed, watch_armed_at = self._antigravity_completion_context(
                    event, continuing=bool(policy_block and event['hook_event_name'] == 'Stop'),
                )
                with self.server.lock:
                    if pretool_block and not soft_question:
                        output, wait, continuing, standby_until = None, None, False, None
                    else:
                        (output, wait, continuing, standby_until) = self.antigravity_decide(event)
                    if event.get('board_stopped'):
                        policy = {}
                        policy_block = False
                    if policy_block and event['hook_event_name'] == 'Stop':
                        continuing = True
                    post_io = self._record_antigravity_activity_locked(
                        event, continuing=continuing, standby_until=standby_until,
                        prefetched_title=prefetched_title,
                        deploy_suppressed=deploy_suppressed, watch_armed_at=watch_armed_at,
                    )
                    dispatch_pending = (
                        not continuing
                        and not is_child
                        and not event.get('cli_runner')
                        and event['hook_event_name'] == 'Stop'
                        and event.get('fully_idle', True)
                        and root_sid in pending_cli_followups(self.server)
                    )
                pending_wh = event.pop('_pending_worker_history', None)
                if pending_wh is not None:
                    _teams.record_worker_history(
                        pending_wh[0],
                        pending_wh[1],
                        role_id=pending_wh[2],
                        provider=pending_wh[3],
                        native_session_id=pending_wh[4],
                    )
                pending_pre = event.pop('_pending_preinvocation_inject', None)
                if pending_pre is not None:
                    output = self._resolve_preinvocation_injection(event, *pending_pre)
                if wait is None:
                    if event.get('_desktop_injected_context') == policy.get('context') and policy.get('context'):
                        policy = {key: value for key, value in policy.items() if key != 'context'}
                    output = hook_bridge.merge_output(event, output, policy)
                if (event['hook_event_name'] == 'PreToolUse' and questions and wait is None
                        and _desktop_native_question_event(event) and output
                        and not hook_bridge._blocked(output, 'PreToolUse')
                        and output.get('continue') is not False):
                    with self.server.lock:
                        task = self.server.sessions.get(root_sid) or {}
                        turn = _desktop_question_turn(event, task)
                        step = event.get('step_idx')
                    if event.get('transcript_path'):
                        pending = antigravity_sessions.pending_desktop_question(event['transcript_path'])
                        if (pending and hook_protocol.canonical_question_key(pending['questions'])
                                == hook_protocol.canonical_question_key(questions)):
                            step = pending.get('planner_step_index', pending.get('step_index'))
                            if step is None:
                                step = event.get('step_idx')
                    hook_protocol.desktop_question_tracker(self.server).remember_pending(
                        ('antigravity', root_sid), questions, step_index=step, turn_id=turn,
                    )
                elif wait is not None and wait.get('kind') == 'question':
                    hook_protocol.desktop_question_tracker(self.server).clear_pending(('antigravity', root_sid))
                if event['hook_event_name'] == 'PreInvocation' and _desktop_native_question_event(event):
                    with self.server.lock:
                        task = self.server.sessions.get(root_sid)
                        if task is not None:
                            task['_desktop_question_turn'] = hook_protocol.host_turn_identity(event)
            finally:
                if reservation is not None:
                    inflight.release(root_sid, reservation)
            _log_worktree_overwrite_outcome(event.get('_worktree_overwrite_audit'), output)
            guest_approval_req = event.get('_guest_approval_ticket')
            if guest_approval_req is not None:
                self._open_guest_antigravity_approval(guest_approval_req)
            persist_excluded = bool(event.get('_persist_excluded'))
            trigger_feishu_question = wait is not None and wait.get('kind') == 'question'
            wake_waiters = event['hook_event_name'] == 'Stop' and bool(event.get('fully_idle')) and not continuing

            def _run_post_response():
                if persist_excluded:
                    persist_observed(self.server)
                self._finish_antigravity_activity_io(post_io)
                observe_main_deploy_hook(self.server, root_sid, event, output, wait=wait)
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

    def _exclude_antigravity_session_locked(self, event):
        from tatai.core.board import remove_session_row
        sid = event['session_id']
        self.server.excluded_sessions.add(sid)
        if remove_session_row(self.server.sessions, sid, reason='antigravity_subagent_hook', source='web.handlers.antigravity._exclude_antigravity_session_locked', excluded=True) is not None:
            event['_persist_excluded'] = True
        self.server.followups.pop(sid, None)
        event['subagent'] = True

    def _prepare_desktop_question_receipt(self, event, root_sid):
        """Deliver outside board.lock; only continuation hooks may recover transcript answers."""
        if not _desktop_native_question_event(event):
            return
        tracker = hook_protocol.desktop_question_tracker(self.server)
        key = ('antigravity', root_sid)
        name = event['hook_event_name']
        if ((name == 'Stop' and event.get('fully_idle', True)) or name == 'Interrupt'
                or event.get('_desktop_new_user_turn')):
            with self.server.lock:
                task = self.server.sessions.get(root_sid)
                if task is not None:
                    task['_desktop_question_epoch'] = task.get('_desktop_question_epoch', 0) + 1
            tracker.clear_pending(key)
            tracker.clear_context(key)
            return
        if name == 'PostToolUse' and event.get('tool_name') == 'ask_question':
            pending = tracker.get_pending(key) or {}
            tool_input = event.get('tool_input') or {}
            questions = antigravity_sessions._parse_ask_question_list(tool_input.get('questions')) or pending.get('questions') or []
            parsed = hook_protocol.parse_antigravity_question_response(event.get('tool_response'), questions)
            if parsed:
                step = None
                tool_step = event.get('step_idx')
                path = event.get('transcript_path')
                question_key = hook_protocol.canonical_question_key(parsed[0])
                recovered = antigravity_sessions.latest_answered_desktop_question(path) if path else None
                if (recovered and hook_protocol.canonical_question_key(recovered['questions']) == question_key):
                    step = recovered.get('planner_step_index')
                    if recovered.get('step_index') is not None:
                        tool_step = recovered['step_index']
                if step is None and path:
                    recovered_pending = antigravity_sessions.pending_desktop_question(path)
                    if (recovered_pending and hook_protocol.canonical_question_key(recovered_pending['questions'])
                            == question_key):
                        step = recovered_pending.get('planner_step_index', recovered_pending.get('step_index'))
                if step is None:
                    step = pending.get('step_index')
                if step is None:
                    step = event.get('step_idx')
                if step is None:
                    step = question_key
                self._report_desktop_question_receipt(event, root_sid, {
                    'planner_step_index': step, 'step_index': tool_step,
                    'questions': parsed[0], 'answers': parsed[1],
                })
                return
            self._recover_desktop_question_receipt(event, root_sid)
        elif name == 'PreInvocation':
            self._recover_desktop_question_receipt(event, root_sid)

    def _recover_desktop_question_receipt(self, event, root_sid):
        if not _desktop_native_question_event(event) or event.get('_desktop_new_user_turn'):
            return False
        with self.server.lock:
            path = event.get('transcript_path') or (getattr(self.server, 'antigravity_transcripts', {}) or {}).get(root_sid)
        answer = antigravity_sessions.latest_answered_desktop_question(path) if path else None
        return bool(answer and self._report_desktop_question_receipt(event, root_sid, answer))

    def _report_desktop_question_receipt(self, event, root_sid, answer):
        if not _desktop_native_question_event(event):
            return False
        tracker = hook_protocol.desktop_question_tracker(self.server)
        key = ('antigravity', root_sid)
        planner_step = answer['planner_step_index']
        tool_step = answer.get('step_index')
        with self.server.lock:
            task = self.server.sessions.get(root_sid) or {}
            if (task.get('answered_desktop_question_step') in {
                    step for step in (planner_step, tool_step) if step is not None}
                    or active_antigravity_desktop_takeover(self.server, root_sid)
                    or antigravity_waits(self.server).pending(root_sid, 'question')):
                return False
            turn = _desktop_question_turn(event, task)
            content_fp = hook_protocol.question_reply_content_fingerprint(
                answer['questions'], answer['answers'],
                turn_id=(turn, task.get('_desktop_question_epoch', 0)),
            )
            task_identity = tuple(task.get(field) for field in (
                'native_session_id', '_last_hook_raw_input_fp', '_desktop_question_turn', '_desktop_question_epoch',
            ))
        aliases = [('desktop-native', planner_step)]
        if tool_step is not None and tool_step != planner_step:
            aliases.append(('desktop-native', tool_step))
        if content_fp:
            aliases.append(('content', content_fp))
        reserved = tracker.reserve_report_any(key, aliases)
        if not reserved:
            return False
        try:
            question_id = f'desktop-native-{planner_step}'
            group = antigravity_queue.question_group({'id': question_id, 'detail': {'questions': answer['questions']}})
            result = hook_bridge.notify_question_answered(
                self.server, root_sid, group, answer['answers'], provider='antigravity',
                delivery_channel='desktop_native', source='desktop_native',
                native_session_id=event.get('native_session_id'), cwd=event.get('cwd'),
                transcript_path=event.get('transcript_path'),
                is_child_continuation=bool(event.get('is_child_continuation')), cli_runner=bool(event.get('cli_runner')),
            ) or {}
            if result.get('_question_answered_delivery_failed'):
                return False
            tracker.mark_reported_all(key, reserved)
            with self.server.lock:
                live = self.server.sessions.get(root_sid)
                if task and live is not None and tuple(live.get(field) for field in (
                    'native_session_id', '_last_hook_raw_input_fp', '_desktop_question_turn', '_desktop_question_epoch',
                )) != task_identity:
                    return True
                tracker.clear_pending(key)
                _stash_desktop_question_context(self.server, root_sid, result.get('context'), turn_id=turn)
                if live is not None:
                    live['answered_desktop_question_step'] = planner_step
                    live.pop('desktop_awaiting_question', None)
                    live['needs_input'] = False
            svc = getattr(self.server, '_feishu_service', None)
            if svc is not None:
                try:
                    svc.notify_question_answered(root_sid)
                except Exception:
                    logging.getLogger(__name__).exception('Unable to clear Antigravity question card for %s', root_sid)
            return True
        except Exception:
            logging.getLogger(__name__).exception('Unable to report Antigravity native question for %s', root_sid)
            return False
        finally:
            tracker.release_report_all(key, reserved)

    def _resolve_preinvocation_injection(self, event, sid, root_sid, cli_runner):
        """Append the ledger and any CLI/team delta outside board.lock."""
        if cli_runner:
            return {}
        goal_context = self._antigravity_goal_context(event, sid, root_sid)
        delta = cli_continuations.consume_unsynced_for_app(root_sid)
        if not delta:
            delta = _teams.consume_worker_delta_for_desktop_hook(root_sid)
        desktop_context = None
        if _desktop_native_question_event(event):
            desktop_context = hook_protocol.desktop_question_tracker(self.server).consume_context(
                ('antigravity', root_sid), turn_id=_desktop_question_turn(event, {}),
            )
            event['_desktop_injected_context'] = desktop_context
        contexts = list(dict.fromkeys(value for value in (
            goal_context, (delta or {}).get('system_message'), desktop_context,
        ) if value))
        if not contexts:
            return {}
        # Antigravity's protobuf scrubber panics on systemMessage.metadata.
        return {'injectSteps': [{'systemMessage': {'systemMessage': '\n\n'.join(contexts)}}]}

    def _antigravity_goal_context(self, event, sid, root_sid):
        if any(event.get(key) for key in (
            'cli_runner', 'is_child_continuation', 'subagent', 'isolated_background',
            'isolated_foreign_root', 'async_rewake', 'ephemeral', 'team_root_session_id',
            'system_trigger', 'internal_worktree_task',
        )):
            return None
        with self.server.lock:
            task = self.server.sessions.get(root_sid) or {}
            if task.get('is_team_worker') or task.get('team_root_session_id'):
                return None
        bound_team = event.get('_prefetched_bound_team')
        if ((bound_team and bound_team[1]) or event.get('_prefetched_team_root')
                or (bound_team is None and any(_teams.root_for_worker_session(x)
                                               for x in dict.fromkeys((sid, root_sid))))
                or any(_teams.is_team_session(x) for x in dict.fromkeys((sid, root_sid)))):
            return None
        native_id = event.get('native_session_id')
        if hook_bridge._is_worktree_deploy_session(self.server, (sid, root_sid, native_id, event.get('launch_id'))):
            return None

        raw = event.get('protocol_prompt')
        if not isinstance(raw, str):
            raw = event.get('prompt')
        for candidate in (raw, event.get('raw_last_user_input')):
            if (goal_anchor._is_automatic_goal(candidate) or antigravity_sessions._is_auto_nudge_content(candidate)
                    or antigravity_sessions.extract_workflow_trigger(candidate)[0] is not None):
                return None
        user_input, _ = hook_protocol.resolve_user_input(self.server, event, host_root=root_sid, raw_prompt_text=raw)
        request_id = user_input['request_id']
        if not user_input['is_human'] or worktree.is_background_turn_trigger(request_id=request_id, session_id=root_sid):
            return None
        if user_input['text'].strip():
            if not request_id:
                identity = hook_protocol.host_turn_identity(event)
                if identity is None:
                    # The policy bridge already tracks native prompt turns, including hosts without a turn ID.
                    turn, _, _ = hook_bridge._turn_payload(self.server, event, 'antigravity', root_sid)
                    identity = ('tracked', turn['turn_id'])
                fingerprint = hook_protocol.prompt_fingerprint(user_input['text'])
                request_id = f'ag-native:{native_id or sid}:{identity[0]}:{identity[1]}:{fingerprint}'
            goal_ledger.record_user_message(
                root_sid, user_input['text'], request_id=request_id, source='hook',
                trigger_distill='lazy', distill_policy='single_agent', cwd=event.get('cwd'),
            )
        path = antigravity_sessions.find_transcript(native_id, event.get('transcript_path'))
        info = antigravity_sessions.context_and_compaction_info(path) if path else {}
        count = info.get('compaction_count')
        marker = f"ag:{count}:{info.get('last_compaction_step')}" if count else ''
        return goal_ledger.consume_single_agent_injection(
            root_sid, compaction_marker=marker, trigger_on_compaction=True, cwd=event.get('cwd'),
        )

    def antigravity_decide(self, event):
        """Hook decision for Antigravity Desktop observation, CLI delta injection, and CLI question cards."""
        from tatai.core.board import remove_session_row
        name, sid = event['hook_event_name'], event['session_id']
        root_sid = event.get('root_board_sid') or sid
        is_child = bool(event.get('is_child_continuation'))
        cli_runner = bool(event.get('cli_runner')) or is_child
        default_out = antigravity_queue.allow_tool_output() if name == 'PreToolUse' else (
            antigravity_queue.allow_stop_output() if name == 'Stop' else {})
        orch_decision = self._desktop_orchestration_tool_decision(event, *(() if is_child else (root_sid,)))
        if orch_decision is not None:
            if not cli_runner and root_sid in antigravity_stops(self.server):
                antigravity_waits(self.server).drop_session(root_sid, {'permission', 'question'})
                return (antigravity_queue.deny_tool_output(CLAUDE_STOP_REASON), None, False, None)
            return (orch_decision, None, False, None)
        denial = self._worktree_tool_denial(event, root_sid)
        overwrite = event.get('_worktree_overwrite')
        default_out = _with_tool_overwrite(default_out, overwrite)
        if event.get('isolated_foreign_root'):
            self._exclude_antigravity_session_locked(event)
            return (denial or self._review_tool_denial(event, root_sid) or default_out, None, False, None)
        if denial:
            return (denial, None, False, None)
        if sid in self.server.excluded_sessions or root_sid in self.server.excluded_sessions:
            return (default_out, None, False, None)
        if event.get('transcript_path') and antigravity_sessions.is_subagent_transcript(event['transcript_path']):
            self.server.excluded_sessions.add(sid)
            remove_session_row(self.server.sessions, sid, reason='antigravity_subagent_hook', source='web.handlers.antigravity.antigravity_decide', excluded=True)
            self.server.followups.pop(sid, None)
            event['subagent'] = True
            return (default_out, None, False, None)
        existing_task = self.server.sessions.get(root_sid) or {}
        takeover = active_antigravity_desktop_takeover(self.server, root_sid)
        if (name == 'Stop' and takeover and not cli_runner and not event.get('board_stopped')
                and not (takeover.get('cancel_stop_seen') and takeover.get('dispatched'))):
            return (default_out, None, True, None)
        desktop_question = bool(
            takeover or existing_task.get('desktop_awaiting_question')
            or (name == 'PreToolUse' and event.get('tool_name') == 'ask_question')
        )
        matched_ignored_bg = (
            not is_child
            and not event.get('cli_runner')
            and not event.get('launch_id')
            and not existing_task.get('created_by_board')
            and not existing_task.get('launch_id')
            and observed_sessions.is_ignored_background_session(
                existing_task,
                title=event.get('prompt'),
                extra_titles=(event.get('annotation_title'),),
                prompt=event.get('raw_last_user_input'),
            )
        )
        if (
            not is_child
            and not event.get('cli_runner')
            and not event.get('launch_id')
            and not existing_task.get('created_by_board')
            and not existing_task.get('launch_id')
            and (event.get('isolated_background') or matched_ignored_bg)
        ):
            if name == 'SessionStart' and not matched_ignored_bg:
                # The first invocation can arrive with the launch marker or persisted transcript.
                return (default_out, None, False, None)
            self._exclude_antigravity_session_locked(event)
            return (default_out, None, False, None)
        from tatai.core import teams as _teams
        team_root = (
            event['_prefetched_team_root']
            if '_prefetched_team_root' in event
            else _teams.root_for_worker_session(sid)
        )
        launch_id = event.get('launch_id')
        launch_entry = antigravity_launches(self.server).get(launch_id) if (launch_id and not is_child) else None
        if isinstance(launch_entry, dict):
            launch_entry['session_id'] = root_sid
            if launch_entry.get('is_team_worker'):
                l_root = launch_entry.get('team_root_session_id')
                if l_root and l_root != sid:
                    wh_args = (
                        l_root,
                        sid,
                        launch_entry.get('team_role_id'),
                        'antigravity',
                        event.get('native_session_id'),
                    )
                    if event.get('_defer_decide_io'):
                        event['_pending_worker_history'] = wh_args
                    else:
                        _teams.record_worker_history(
                            l_root,
                            sid,
                            role_id=launch_entry.get('team_role_id'),
                            provider='antigravity',
                            native_session_id=event.get('native_session_id'),
                        )
                    team_root = l_root
        task = self.server.sessions.get(root_sid) or {}
        effective_launch = launch_id or task.get('launch_id')
        waits = antigravity_waits(self.server)
        stops = antigravity_stops(self.server)
        if not cli_runner and name == 'PreInvocation' and task.get('status') != 'running':
            stops.pop(root_sid, None)
        if not cli_runner and name == 'PreToolUse' and root_sid in stops:
            waits.drop_session(root_sid, {'permission', 'question'})
            return (antigravity_queue.deny_tool_output(CLAUDE_STOP_REASON), None, False, None)
        if not cli_runner and name in {'PreInvocation', 'PostInvocation'} and stops.pop(root_sid, None) is not None:
            waits.drop_session(root_sid, {'permission', 'question', 'standby'})
            event['board_stopped'] = True
            return (antigravity_queue.terminate_invocation_output(CLAUDE_STOP_REASON), None, False, None)
        if not cli_runner and name == 'Stop' and event.get('fully_idle', True):
            stops.pop(root_sid, None)
            if event.get('board_stopped') or event.get('custom_terminated'):
                waits.drop_session(root_sid, {'permission', 'question', 'standby'})
                event['board_stopped'] = True
                return (antigravity_queue.allow_stop_output(), None, False, None)
        if name == 'PreInvocation':
            waits.drop_session(root_sid, {'standby', 'question', 'permission'})
            if event.get('_defer_decide_io'):
                event['_pending_preinvocation_inject'] = (sid, root_sid, cli_runner)
                return ({}, None, False, None)
            return (self._resolve_preinvocation_injection(event, sid, root_sid, cli_runner), None, False, None)
        if name in {'PostInvocation', 'PostToolUse'}:
            return ({}, None, False, None)
        if name == 'PreToolUse':
            fstate = self.server.followups.get(root_sid) or {}
            board_driven = _antigravity_board_driven_turn(self.server, event, root_sid, task)
            if board_driven and fstate.get('confirmation_stage') == 'restating' and (pending_board_request(root_sid) or {}).get('phase') == 'restating':
                return (antigravity_queue.deny_tool_output('这是看板发起的需求复述轮次；本轮只复述并等待网页确认，不调用工具。'), None, False, None)
            if antigravity_can_read_upload(root_sid, event.get('tool_name'), event.get('tool_input'), launch_id=effective_launch):
                return (_with_tool_overwrite(antigravity_queue.auto_approve_tool_output(), overwrite), None, False, None)
            review_denial = self._review_tool_denial(event, sid, root_sid)
            if review_denial is not None:
                return (review_denial, None, False, None)
            guest_policy = fstate.get('guest_tool_policy') if board_driven else None
            tool_name = event.get('tool_name') or ''
            if guest_policy == 'readonly' and tool_name not in _ANTIGRAVITY_READONLY_TOOLS:
                _set_worktree_audit_source(event, 'permission')
                return (
                    antigravity_queue.deny_tool_output('当前为访客只读问答模式，禁止修改文件、执行命令或调用外部变更工具，请直接基于现有上下文回复。'),
                    None,
                    False,
                    None,
                )
            if guest_policy == 'owner_approval' and tool_name not in _ANTIGRAVITY_READONLY_TOOLS:
                _set_worktree_audit_source(event, 'permission')
                guest_name = fstate.get('guest_name') or '访客'
                wait_ticket = waits.open(
                    root_sid,
                    'permission',
                    antigravity_queue.DECISION_TIMEOUT,
                    {
                        'tool_name': tool_name,
                        'tool_input': event.get('tool_input'),
                        'guest_name': guest_name,
                        'overwrite': overwrite,
                        'worktree_overwrite_audit': event.get('_worktree_overwrite_audit'),
                    },
                )
                event['_guest_approval_ticket'] = {
                    'session_id': root_sid,
                    'wait_id': wait_ticket['id'],
                    'tool_name': tool_name,
                    'tool_input': event.get('tool_input') if isinstance(event.get('tool_input'), dict) else {},
                    'guest_name': guest_name,
                }
                return (None, {'ticket': wait_ticket['id'], 'kind': 'permission'}, False, None)
            if tool_name == 'ask_question' and isinstance(event.get('tool_input'), dict):
                questions = antigravity_sessions._parse_ask_question_list(event['tool_input'].get('questions'))
                if questions and _is_board_owned_antigravity_question(
                    self.server, event, root_sid, task, board_driven=board_driven,
                ):
                    ticket = waits.open(root_sid, 'question', antigravity_queue.HEADLESS_DECISION_TIMEOUT, {
                        'questions': questions, 'tool_input': event['tool_input'],
                        'step_index': event.get('step_idx'),
                        'canonical_key': hook_protocol.canonical_question_key(questions),
                    })
                    return (None, {'ticket': ticket['id'], 'kind': 'question'}, False, None)
            return (default_out, None, False, None)
        if name == 'Stop':
            if not event.get('fully_idle', True):
                return (antigravity_queue.allow_stop_output(), None, True, None)
            waits.drop_session(root_sid, {'permission', 'question', 'standby'})
            return (antigravity_queue.allow_stop_output(), None, False, None)
        return (default_out, None, False, None)

    def _open_guest_antigravity_approval(self, req):
        """Bridge a guest-triggered Antigravity PreToolUse pause onto ApprovalStore (owner board + Feishu)."""
        from tatai.core.approvals import model as amodel
        sid = req['session_id']
        wait_id = req['wait_id']
        tool_name = req['tool_name'] or 'tool'
        tool_input = req['tool_input'] or {}
        guest_name = req.get('guest_name') or '访客'
        waits = antigravity_waits(self.server)
        approvals = board_approvals(self.server)
        kind = (
            'command' if tool_name in _ANTIGRAVITY_CMD_TOOLS
            else ('file_change' if tool_name in _ANTIGRAVITY_EDIT_TOOLS else 'tool')
        )
        command = (
            tool_input.get('CommandLine') or tool_input.get('commandLine') or tool_input.get('command') or ''
        )
        target_path = tool_input.get('Path') or tool_input.get('TargetFile') or tool_input.get('path') or ''
        headline = (command or target_path or tool_name).strip().splitlines()[0][:120]
        title = f'[访客 · {guest_name}] {headline}'
        summary = antigravity_queue.describe_permission(tool_name, tool_input)[:600]

        def _on_decide(resolution):
            decision = 'allow' if resolution.decision in (amodel.ALLOW_ONCE, amodel.ALLOW_SESSION) else 'deny'
            waits.resolve(sid, 'permission', wait_id, decision)

        try:
            ticket = approvals.open(
                session_id=sid,
                endpoint='antigravity_app',
                channel='antigravity_guest_hook',
                kind=kind,
                tool=tool_name,
                title=title,
                summary=summary,
                detail={'command': command or None, 'raw': tool_input, 'guest_name': guest_name},
                options=(amodel.ALLOW_ONCE, amodel.DENY),
                ttl=antigravity_queue.DECISION_TIMEOUT,
                on_decide=_on_decide,
            )
            with self.server.lock:
                cur = waits.poll(wait_id)
                if cur is not None:
                    cur['detail']['approval_ticket_id'] = ticket['id']
        except Exception:
            waits.resolve(sid, 'permission', wait_id, 'deny')

    def handle_antigravity_wait(self):
        """An Antigravity Hook process polls its question ticket while holding the CLI turn."""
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
        audit = None
        with self.server.lock:
            waits = antigravity_waits(self.server)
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
                output = antigravity_queue.deny_tool_output('看板问题等待超时，请直接说明假设并继续') if kind == 'question' else antigravity_queue.allow_tool_output()
            elif kind in {'permission', 'question'} and sid in antigravity_stops(self.server):
                output, done = antigravity_queue.deny_tool_output(CLAUDE_STOP_REASON), True
            elif ticket['result'] is not None:
                result = ticket['result']
                if kind == 'permission':
                    output = (antigravity_queue.auto_approve_tool_output() if result == 'allow'
                              else antigravity_queue.deny_tool_output('已在会话看板拒绝执行该命令'))
                elif kind == 'question' and isinstance(result, dict) and isinstance(result.get('__hook_output__'), dict):
                    output = result['__hook_output__']
                else:
                    output = antigravity_queue.answer_question_output(ticket['detail'].get('questions'), result)
                done = True
            if done:
                if kind == 'permission':
                    output = _with_tool_overwrite(output, ticket['detail'].get('overwrite'))
                    audit = ticket['detail'].get('worktree_overwrite_audit')
                approval_tid = ticket.get('detail', {}).get('approval_ticket_id')
                if approval_tid and ticket['result'] is None:
                    try:
                        board_approvals(self.server).cancel(approval_tid, 'wait_ended')
                    except Exception:
                        pass
                waits.close(ticket_id)
                if task and kind in {'permission', 'question'}:
                    task['needs_input'] = False
        _log_worktree_overwrite_outcome(audit, output)
        self.send_json(200, {'done': done, 'output': output})

    def _prefetch_antigravity_title(self, event):
        """Read transcript title before acquiring `self.server.lock` when hook prompt is absent."""
        if event.get('subagent') or event.get('is_child_continuation'):
            return None
        transcript_hint = event.get('transcript_path')
        if not transcript_hint:
            return None
        if _extract_antigravity_hook_prompt(event):
            return None
        sid = event.get('session_id')
        if sid:
            with self.server.lock:
                existing = self.server.sessions.get(sid)
                existing_title = existing.get('title') if isinstance(existing, dict) else None
            if existing is not None and existing_title != 'Antigravity 任务':
                return None
        return antigravity_sessions.first_title(transcript_hint)

    def record_antigravity_activity(self, event, continuing=False, standby_until=None):
        """Drive Antigravity session observation from official Hook events while keeping child CLI runs merged."""
        prefetched_title = self._prefetch_antigravity_title(event)
        deploy_suppressed, watch_armed_at = self._antigravity_completion_context(event, continuing)
        with self.server.lock:
            post_io = self._record_antigravity_activity_locked(
                event, continuing=continuing, standby_until=standby_until,
                prefetched_title=prefetched_title,
                deploy_suppressed=deploy_suppressed, watch_armed_at=watch_armed_at,
            )
        self._finish_antigravity_activity_io(post_io)

    def _antigravity_completion_context(self, event, continuing=False):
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
            if (event.get('fully_idle', True) and not event.get('subagent')
                    and not event.get('is_child_continuation')
                    and not team_orchestrator.is_team_run_active(sid)):
                deploy_suppressed = worktree.prepare_post_deploy_report_wait(self.server, sid)
            else:
                deploy_suppressed = worktree.handoff_completion_suppressed(self.server, sid)
        except Exception:
            deploy_suppressed = False
        return deploy_suppressed, watch_armed_at

    def _record_antigravity_activity_locked(self, event, continuing=False, standby_until=None, prefetched_title=None,
                                            *, deploy_suppressed=False, watch_armed_at=None):
        """Update in-memory Antigravity session state under `self.server.lock` and return deferred I/O work."""
        from tatai.core.board import remove_session_row
        if event.get('subagent'):
            return None
        name, sid = event['hook_event_name'], event['session_id']
        root_sid = event.get('root_board_sid') or sid
        is_child = bool(event.get('is_child_continuation'))
        cli_runner = bool(event.get('cli_runner')) or is_child
        now = time.time()
        changed = False
        should_persist = False
        stats_path = None
        need_stats = False
        sidecar_settle = None
        sidecar_promoted_req = None
        hook_prompt = _extract_antigravity_hook_prompt(event)
        if sid in self.server.excluded_sessions or root_sid in self.server.excluded_sessions:
            return None
        takeover = active_antigravity_desktop_takeover(self.server, root_sid)
        if takeover and not cli_runner and not event.get('board_stopped'):
            if name == 'Stop':
                if takeover.get('cancel_stop_seen') and takeover.get('dispatched'):
                    antigravity_desktop_takeovers(self.server).pop(root_sid, None)
                else:
                    takeover['cancel_stop_seen'] |= event.get('fully_idle', True)
                    return None
            elif name == 'PreInvocation' and takeover['dispatched']:
                antigravity_desktop_takeovers(self.server).pop(root_sid)
            else:
                takeover = None
        transcript_hint = event.get('transcript_path')
        if transcript_hint:
            transcripts = getattr(self.server, 'antigravity_transcripts', None)
            if transcripts is None:
                transcripts = self.server.antigravity_transcripts = {}
            transcripts[sid] = transcript_hint
        persist_sid = root_sid if is_child else sid
        was_new = False
        popped_child = False
        prev_snap = None
        target_task = None
        if is_child:
            popped_child = remove_session_row(self.server.sessions, sid, reason='merged_cli_child', source='web.handlers.antigravity._record_antigravity_activity_locked') is not None
            root_task = self.server.sessions.get(root_sid)
            if root_task is not None:
                prev_snap = _observed_persist_snapshot(root_task)
                hook_model = observed_sessions.clean_model_name(event.get('model'))
                if hook_model:
                    root_task['model'] = hook_model
                if root_task.get('status') == 'running':
                    if not worktree.is_background_turn_trigger(
                        followup=self.server.followups.get(root_sid), task=root_task,
                    ):
                        root_task['last_activity_at'] = now
                    root_task['updated_at'] = now
                    if name == 'PreToolUse' and event.get('tool_name') == 'ask_question':
                        root_task['needs_input'] = True
                    changed = True
                target_task = root_task
                changed = changed or popped_child or _observed_persist_snapshot(root_task) != prev_snap
        else:
            current = self.server.sessions.get(sid)
            was_new = current is None
            fstate = self.server.followups.get(sid) or {}
            active_cli = cli_runner and _is_cli_runner(fstate.get('bridge')) and fstate.get('status') in {'starting', 'running'}
            if current is None:
                if name in {'PostToolUse', 'PostInvocation'} or (
                    name == 'SessionStart' and event.get('isolated_background')
                ):
                    return None
                title = prefetched_title
                if not title and hook_prompt:
                    title = hook_prompt.splitlines()[0][:120]
                if not title and name == 'SessionStart' and not event.get('launch_id'):
                    return None
                self.server.sessions[sid] = {'session_id': sid, 'created_at': now, 'title': title or 'Antigravity 任务'}
                current = self.server.sessions[sid]
                if event.get('_hook_raw_input_fp'):
                    current['_last_hook_raw_input_fp'] = event['_hook_raw_input_fp']
            else:
                prev_snap = _observed_persist_snapshot(current)
                if current.get('title') == 'Antigravity 任务':
                    title = prefetched_title
                    if not title and hook_prompt:
                        title = hook_prompt.splitlines()[0][:120]
                    if title:
                        current['title'] = title
            launch_info = (antigravity_launches(self.server).get(event.get('launch_id')) or {}) if event.get('launch_id') else {}
            launch_cwd = launch_info.get('cwd')
            cwd = event.get('worktree_cwd') or launch_cwd or event.get('cwd') or current.get('cwd')
            current.update(provider='antigravity', native_session_id=event['native_session_id'], observed_by_board=True)
            if event.get('launch_id'):
                current['launch_id'] = event['launch_id']
            if launch_info.get('is_team_worker'):
                current['is_team_worker'] = True
            tpath_for_origin = transcript_hint or (getattr(self.server, 'antigravity_transcripts', None) or {}).get(sid)
            launch_transport = launch_info.get('transport') or ('cli' if event.get('launch_id') and launch_info.get('runner') else None)
            if apply_session_origin(current, transcript_path=tpath_for_origin, launch_transport=launch_transport):
                changed = True
            if cwd:
                current.update(cwd=cwd, project_name=Path(cwd).name)
            hook_model = observed_sessions.clean_model_name(event.get('model'))
            if hook_model:
                current['model'] = hook_model
            if active_cli and current.get('status') == 'running':
                current.pop('completed_at', None)
                if hook_prompt:
                    current['last_user_input'] = hook_prompt
                if worktree.is_background_turn_trigger(followup=fstate, task=current):
                    _remember_background_turn(current, fstate)
                else:
                    current['last_activity_at'] = now
                current['updated_at'] = now
                if name == 'PreToolUse' and event.get('tool_name') == 'ask_question':
                    current['needs_input'] = True
                    current['last_activity_at'] = now
                changed = True
            elif not active_cli:
                status = current.get('status')
                previous_turn = current.get('turn_id')
                turn_tag = f"exec-{event['execution_num']}" if event.get('execution_num') is not None else (
                    f"inv-{event['invocation_num']}" if event.get('invocation_num') is not None else previous_turn or 'agy-turn')
                completed_at = current.get('completed_at') or current.get('updated_at') or 0
                recent_completion = status == 'completed' and now - completed_at < COMPLETION_GRACE_SECONDS
                activity_hook = name in {'SessionStart', 'PreInvocation', 'PreToolUse', 'PostToolUse', 'PostInvocation'}
                if (name == 'PreInvocation'
                        or (activity_hook and status == 'running')
                        or (name == 'SessionStart' and status != 'completed')
                        or (name == 'PreToolUse' and (
                            current.get('last_event') == 'host_idle_verified'
                            or (not recent_completion and turn_tag != previous_turn)
                        ))):
                    current['turn_id'] = turn_tag
                    if hook_prompt:
                        current['last_user_input'] = hook_prompt
                    if name == 'PreInvocation' and fstate.get('status') not in {'starting', 'waiting_relay', 'running', 'waiting_session'}:
                        if _clear_settled_followup(self.server, sid):
                            fstate = {}
                            finish_background_activity(current, silent=False)
                    is_board_input = bool(
                        event.get('raw_last_user_input')
                        and antigravity_sessions.extract_board_followup(event['raw_last_user_input'])[0] is not None
                    )
                    is_sidecar_active = (
                        fstate.get('transport') == 'app_sidecar'
                        and fstate.get('status') in {'starting', 'running', 'waiting_relay'}
                    )
                    if name == 'PreInvocation':
                        if event.get('board_driven_turn') is False:
                            current.pop('board_driven_turn', None)
                        elif event.get('board_driven_turn') or takeover or is_board_input or is_sidecar_active or cli_runner:
                            current['board_driven_turn'] = True
                        elif event.get('invocation_num') in {None, 1}:
                            current.pop('board_driven_turn', None)
                    if status != 'running' or (name == 'PreInvocation' and event.get('invocation_num') == 1):
                        current['prompt_at'] = now
                        current['turn_started_at'] = now
                        current.pop('current_turn_tokens', None)
                        current.pop('current_turn_usage', None)
                    elif name == 'PreInvocation' and event.get('invocation_num') is None:
                        current.setdefault('prompt_at', current.get('turn_started_at') or now)
                        current.setdefault('turn_started_at', current['prompt_at'] or now)
                    current.pop('standby_until', None)
                    current.pop('standby_closed_at', None)
                    current.pop('last_error', None)
                    current.pop('completed_at', None)
                    if (name == 'PreToolUse' and event.get('tool_name') == 'ask_question'
                            and not antigravity_waits(self.server).pending(sid, 'question')):
                        current['desktop_awaiting_question'] = True
                    else:
                        current.pop('desktop_awaiting_question', None)
                    if worktree.is_background_turn_trigger(followup=fstate, task=current):
                        _remember_background_turn(current, fstate)
                        if current.get('desktop_awaiting_question'):
                            current['last_activity_at'] = now
                    else:
                        finish_background_activity(current, silent=False)
                        current.update(last_turn_trigger_kind='human', last_activity_at=now, app_unread=False)
                    current.update(status='running', status_pending=False, updated_at=now, last_event=name)
                    if (fstate.get('transport') == 'app_sidecar'
                            and fstate.get('status') in {'starting', 'waiting_relay'}
                            and antigravity_sidecar(self.server).is_job_claimed_or_done(fstate.get('sidecar_job_id'))):
                        fstate.update(status='running', notice=None, error=None, updated_at=now)
                        sidecar_promoted_req = fstate.get('client_request_id')
                    changed = True
                elif name == 'Stop' and continuing:
                    if status != 'completed':
                        current['turn_id'] = turn_tag
                        current.pop('standby_closed_at', None)
                        current.pop('desktop_awaiting_question', None)
                        current.pop('completed_at', None)
                        current.update(status='running', needs_input=False, last_event='background_wait')
                        if not worktree.is_background_turn_trigger(followup=fstate, task=current):
                            current['last_activity_at'] = now
                        changed = True
                elif name in {'Stop', 'StopFailure', 'SessionEnd'} and (name != 'SessionEnd' or status == 'running'):
                    from tatai.core import team_orchestrator
                    team_root_busy = team_orchestrator.is_team_run_active(sid)
                    is_bg = worktree.is_background_turn_trigger(current.get('last_turn_trigger_kind'),
                                                               followup=fstate, task=current)
                    failed = name == 'StopFailure' or bool(event.get('error'))
                    silent = worktree.silent_background_watch_handoff(
                        current, is_background_turn=is_bg, watch_armed_at=watch_armed_at,
                        has_error=failed or bool(event.get('user_canceled') or event.get('board_stopped')),
                    )
                    current['turn_id'] = turn_tag
                    current.pop('desktop_awaiting_question', None)
                    current.pop('answered_desktop_question_step', None)
                    current.pop('board_driven_turn', None)
                    current.pop('_mid_turn_request_id', None)
                    current.pop('standby_until', None)
                    current.pop('active_subagents', None)
                    if team_root_busy:
                        current.update(
                            worker_status='completed',
                            needs_input=False,
                            updated_at=now,
                            last_activity_at=now,
                            last_event=name,
                        )
                    else:
                        waiting_non_terminal = deploy_suppressed
                        started = current.pop('turn_started_at', None)
                        current.pop('current_turn_tokens', None)
                        current.pop('current_turn_usage', None)
                        current.update(status='completed', status_pending=False, needs_input=False, updated_at=now,
                                       completed_at=now, last_event=name)
                        if not silent:
                            current.update(last_activity_at=now,
                                           app_unread=failed or (not event.get('user_canceled') and not waiting_non_terminal))
                        finish_background_activity(current, silent=silent,
                                                   seen_at=getattr(self.server, 'read_markers', {}).get(sid, 0))
                        if event.get('error'):
                            current['last_error'] = event['error']
                        else:
                            current.pop('last_error', None)
                        if isinstance(started, (int, float)):
                            current['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                    stats_path = getattr(self.server, 'antigravity_transcripts', {}).get(sid)
                    need_stats = True
                    if (fstate.get('transport') == 'app_sidecar'
                            and (fstate.get('status') == 'running'
                                 or (fstate.get('status') in {'starting', 'waiting_relay'}
                                     and antigravity_sidecar(self.server).is_job_claimed_or_done(fstate.get('sidecar_job_id'))))):
                        sidecar_settle = {
                            'confirmation_stage': fstate.get('confirmation_stage'),
                            'board_stopped': bool(event.get('board_stopped')),
                            'user_canceled': bool(event.get('user_canceled')),
                            'error': event.get('error'),
                            'native_id': event.get('native_session_id'),
                            'transcript_path': stats_path,
                            'expected_job_id': fstate.get('sidecar_job_id'),
                            'expected_req_id': fstate.get('client_request_id'),
                        }
                    changed = True
                if (activity_hook and event.get('board_stopped') and fstate.get('transport') == 'app_sidecar'
                        and fstate.get('status') in {'starting', 'waiting_relay', 'running'}
                        and antigravity_sidecar(self.server).is_job_claimed_or_done(fstate.get('sidecar_job_id'))):
                    sidecar_settle = {
                        'confirmation_stage': fstate.get('confirmation_stage'),
                        'board_stopped': True,
                        'user_canceled': False,
                        'error': None,
                        'native_id': event.get('native_session_id'),
                        'transcript_path': None,
                        'expected_job_id': fstate.get('sidecar_job_id'),
                        'expected_req_id': fstate.get('client_request_id'),
                    }
            target_task = current
            if prev_snap is not None and _observed_persist_snapshot(current) != prev_snap:
                changed = True
        if event.get('board_stopped'):
            root_task = self.server.sessions.get(root_sid)
            if root_task is not None and (root_task.get('status') != 'completed'
                                          or (name == 'Stop' and not is_child and changed)):
                mark_claude_stopped(root_task, now=now)
                root_task['completed_at'] = now
                changed = True
        activity_gen = 0
        if target_task is not None:
            activity_gen = int(target_task.get('_activity_gen') or 0) + 1
            target_task['_activity_gen'] = activity_gen
        if changed and target_task is not None:
            new_snap = _observed_persist_snapshot(target_task)
            heartbeat_only = (
                name in _HEARTBEAT_HOOK_EVENTS
                and not was_new
                and not popped_child
                and not sidecar_promoted_req
                and not sidecar_settle
                and prev_snap is not None
                and prev_snap[0] == 'running'
                and new_snap == prev_snap
            )
            persist_at = getattr(self.server, '_observed_persist_at', None)
            if not isinstance(persist_at, dict):
                persist_at = {}
                self.server._observed_persist_at = persist_at
            last_flush = persist_at.get(persist_sid)
            if (
                not heartbeat_only
                or last_flush is None
                or not (0.0 <= (now - last_flush) < _OBSERVED_PERSIST_THROTTLE_SECONDS)
            ):
                should_persist = True
                persist_at[persist_sid] = now
        return {
            'sid': sid,
            'native_id': event.get('native_session_id'),
            'changed': changed,
            'should_persist': should_persist,
            'stats_path': stats_path,
            'need_stats': need_stats,
            'activity_gen': activity_gen,
            'sidecar_settle': sidecar_settle,
            'sidecar_promoted_req': sidecar_promoted_req,
        }

    def _finish_antigravity_activity_io(self, post_io):
        """Run transcript stats, follow-up settlement, and observed-session persistence outside `self.server.lock`."""
        if not post_io:
            return
        sid = post_io['sid']
        native_id = post_io.get('native_id')
        changed = post_io['changed']
        should_persist = post_io['should_persist']
        stats_path = post_io['stats_path']
        need_stats = post_io.get('need_stats')
        gen = int(post_io.get('activity_gen') or 0)
        sidecar_settle = post_io['sidecar_settle']
        sidecar_promoted_req = post_io['sidecar_promoted_req']
        if not stats_path and need_stats and native_id:
            stats_path = antigravity_sessions.find_transcript(native_id)
            if stats_path and sidecar_settle and not sidecar_settle.get('transcript_path'):
                sidecar_settle['transcript_path'] = stats_path
        mark_dirty = getattr(antigravity_sessions, 'mark_native_dirty', None)
        if callable(mark_dirty) and native_id:
            mark_dirty(native_id)
        if sidecar_promoted_req and not sidecar_settle:
            followup_outbox.sync_from_followup(sid, sidecar_promoted_req, status='running')
        if stats_path:
            stats = dict(antigravity_sessions.turn_stats(stats_path))
            detail = dict(antigravity_sessions.turn_metrics_summary(stats_path))
            if 'last_turn_usage' in detail:
                stats['last_turn_usage'] = detail['last_turn_usage']
            if 'last_turn_duration_ms' in detail:
                stats['_fallback_duration_ms'] = detail['last_turn_duration_ms']
            if 'model' in stats:
                cleaned_stat_model = observed_sessions.clean_model_name(stats.pop('model'))
                if cleaned_stat_model:
                    stats['model'] = cleaned_stat_model
            if stats:
                fallback_dur = stats.pop('_fallback_duration_ms', None)
                with self.server.lock:
                    current = self.server.sessions.get(sid)
                    if current is not None:
                        cur_gen = int(current.get('_activity_gen') or 0)
                        if 'model' in stats:
                            stat_model = stats.pop('model')
                            if not current.get('model') or cur_gen == gen:
                                current['model'] = stat_model
                        if int(current.get('_turn_stats_gen') or 0) <= gen:
                            if stats:
                                current.update(stats)
                            if fallback_dur is not None and current.get('last_turn_duration_ms') is None:
                                current['last_turn_duration_ms'] = fallback_dur
                            current['_turn_stats_gen'] = gen
        if sidecar_settle:
            expected_job_id = sidecar_settle.get('expected_job_id')
            expected_req_id = sidecar_settle.get('expected_req_id')
            with self.server.lock:
                fstate = (self.server.followups.get(sid) or {}) if hasattr(self.server, 'followups') else {}
                task = self.server.sessions.get(sid)
                active_fstate = (
                    fstate.get('transport') == 'app_sidecar'
                    and fstate.get('sidecar_job_id') == expected_job_id
                    and fstate.get('client_request_id') == expected_req_id
                    and fstate.get('status') in {'starting', 'waiting_relay', 'running'}
                )
                should_settle = active_fstate
                preserve_running_task = (
                    task is not None
                    and task.get('status') == 'running'
                    and int(task.get('_activity_gen') or 0) > gen
                )
            if not should_settle:
                if changed and should_persist:
                    persist_observed(self.server)
                return
            extra_kwargs = {'_preserve_task_status': True} if preserve_running_task else {}
            if (sidecar_settle['confirmation_stage'] == 'restating'
                    and (pending_board_request(sid) or {}).get('phase') == 'restating'
                    and not sidecar_settle['board_stopped']
                    and not sidecar_settle['user_canceled']
                    and not sidecar_settle['error']):
                restatement = _latest_antigravity_assistant_text(
                    self.server,
                    sid,
                    native_id=sidecar_settle['native_id'],
                    transcript_hint=sidecar_settle['transcript_path'],
                )
                awaiting = mark_awaiting_confirmation(sid, restatement)
                self.server.update_followup(sid, status='completed', confirmation_pending=awaiting, **extra_kwargs)
            elif sidecar_settle['board_stopped']:
                self.server.update_followup(sid, status='failed', stopped=True, error='这条追问已在看板上停止，没有执行完', **extra_kwargs)
            elif sidecar_settle['user_canceled']:
                self.server.update_followup(sid, status='failed', stopped=True, error='这条追问已在 Antigravity 中取消', **extra_kwargs)
            elif sidecar_settle['error']:
                self.server.update_followup(sid, status='failed', error=sidecar_settle['error'], **extra_kwargs)
            else:
                self.server.update_followup(sid, status='completed', **extra_kwargs)
        elif changed and should_persist:
            persist_observed(self.server)
