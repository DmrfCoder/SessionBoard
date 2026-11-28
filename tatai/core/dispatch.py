"""Dispatching board follow-ups across hosts: the CLI or App Server turn for a queued or typed
follow-up, the queue that waits for a session to go idle, mapping child continuations back to their
root session, terminal resume commands and the confirmation hand-off."""
import time

import cli_continuations
import cli_turn_runner
from confirmation_gate import finish_board_restatement

from tatai import paths
from tatai.core.followup_state import _is_cli_runner, pending_cli_followups
from tatai.core.prompts import editable_prompt
from tatai.hosts.antigravity.app import dispatch_antigravity_sidecar_followup, expire_stale_sidecar_jobs
from tatai.hosts.antigravity.state import effective_antigravity_transport
from tatai.hosts.antigravity.turns import launch_antigravity_followup
from tatai.hosts.claude.turns import launch_claude_followup
from tatai.hosts.codex.turns import launch_codex_followup
from tatai.hosts.codex.watch import retry_waiting_followups
from tatai.hosts import registry as host_registry


def mark_awaiting_confirmation(session_id, restatement=''):
    """Transition a pending board confirmation request from restating to awaiting."""
    return finish_board_restatement(session_id, summary=restatement if isinstance(restatement, str) else '')


def terminal_resume_command(task):
    """Build a shell-safe terminal resume command for the session's active CLI ID."""
    if not isinstance(task, dict):
        return None
    provider = task.get('provider') or 'codex'
    try:
        adapter = host_registry.get_adapter(provider)
    except KeyError:
        return None
    return adapter.terminal_resume_command(task)


def resolve_board_session(board, provider, sid, native_id=None, root_hint=None, cwd=None):
    """Map a child CLI continuation ID to `(root_session_id, True)` or `(sid, False)`."""
    mapped = cli_continuations.root_for_child(sid, provider)
    if not mapped and native_id:
        mapped = cli_continuations.root_for_child(native_id, provider)
    if mapped and mapped != sid:
        return mapped, True
    if root_hint and root_hint != sid and native_id:
        runner_to_bind = None
        unmapped_subagent = False
        with board.lock:
            fstate = board.followups.get(root_hint)
            runner = fstate.get('bridge') if isinstance(fstate, dict) and fstate.get('status') in {'starting', 'running'} else None
            if _is_cli_runner(runner):
                locked_native = getattr(runner, 'native_session_id', None)
                if locked_native is None:
                    runner_to_bind = runner
                elif locked_native != native_id.lower():
                    unmapped_subagent = True
        if runner_to_bind is not None:
            runner_to_bind.bind_external_native_id(native_id)
            mapped = cli_continuations.root_for_child(sid, provider) or cli_continuations.root_for_child(native_id, provider)
            if mapped and mapped != sid:
                return mapped, True
        elif unmapped_subagent:
            with board.lock:
                board.excluded_sessions.add(sid)
                board.sessions.pop(sid, None)
            return sid, False
    return sid, False


def sticky_model_effort(provider, task, model, effort):
    """Each `claude -p` / `agy -p` turn is a fresh process that forgets the previous
    turn's --model/--effort, so "沿用当前" re-sends the session's last known values."""
    if model is None and provider == 'claude':
        try:
            cli_turn_runner.validate_model_effort(provider, task.get('model'), None)
            model = task.get('model') or None
        except ValueError:
            pass
    if effort is None:
        try:
            cli_turn_runner.validate_model_effort(provider, None, task.get('effort'))
            effort = task.get('effort') or None
        except ValueError:
            pass
    return model, effort


def launch_cli_followup_spec(board, session_id, spec):
    """Launch one Turbo CLI / AppServer continuation turn for Codex, Claude, or Antigravity."""
    provider = spec['provider']
    request_id = spec['request_id']
    prompt = spec['prompt']
    clean_prompt = spec.get('clean_prompt') or editable_prompt(prompt) or ''
    model = spec.get('model')
    effort = spec.get('effort')
    stage = spec.get('stage')
    guest_tool_policy = spec.get('guest_tool_policy')
    read_only = (stage == 'restating') or (guest_tool_policy == 'readonly')
    image_paths = spec.get('image_paths') or []

    with board.lock:
        task = dict(board.sessions.get(session_id) or {})
    if not task:
        raise RuntimeError('任务未被看板收录')
    cwd = task.get('cwd')
    native = task.get('native_session_id') or session_id
    if provider in ('claude', 'antigravity'):
        model, effort = sticky_model_effort(provider, task, model, effort)

    if provider == 'codex':
        return launch_codex_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            prompt=prompt, read_only=read_only, request_id=request_id, stage=stage,
            guest_tool_policy=guest_tool_policy)

    if provider == 'claude':
        return launch_claude_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            native=native, prompt=prompt, read_only=read_only, request_id=request_id, stage=stage, task=task,
            guest_tool_policy=guest_tool_policy)

    if provider == 'antigravity':
        return launch_antigravity_followup(
            board, session_id, clean_prompt=clean_prompt, cwd=cwd, effort=effort, image_paths=image_paths, model=model,
            native=native, prompt=prompt, read_only=read_only, request_id=request_id, stage=stage, task=task,
            guest_tool_policy=guest_tool_policy)

    raise ValueError(f'unsupported CLI continuation provider: {provider}')


def dispatch_ready_cli_followups(board):
    """Auto-start any follow-up queued while its Desktop App session was mid-turn."""
    ready = []
    with board.lock:
        queued = pending_cli_followups(board)
        for sid, spec in list(queued.items()):
            task = board.sessions.get(sid)
            if not task:
                queued.pop(sid, None)
                continue
            if task.get('status') == 'completed':
                ready.append((sid, queued.pop(sid)))
    for sid, spec in ready:
        try:
            use_sidecar = spec.get('transport') == 'app_sidecar'
            if use_sidecar:
                with board.lock:
                    task_snap = dict(board.sessions.get(sid) or {})
                    agy_hint = getattr(board, 'antigravity_transcripts', {}).get(sid)
                if task_snap and effective_antigravity_transport(task_snap, transcript_hint=agy_hint) != 'app':
                    use_sidecar = False
                    spec = dict(spec, prompt=spec.get('raw_prompt') or spec['prompt'])
                    spec.pop('transport', None)
            if use_sidecar:
                dispatch_antigravity_sidecar_followup(board, sid, spec)
            else:
                launch_cli_followup_spec(board, sid, spec)
        except Exception as exc:
            try:
                board.update_followup(sid, status='failed', error=str(exc)[:500])
            except Exception:
                pass


def watch_waiting_followups(board):
    while True:
        try:
            retry_waiting_followups(board)
            dispatch_ready_cli_followups(board)
            expire_stale_sidecar_jobs(board)
        except Exception as exc:
            with (paths.DATA_DIR / 'companion.log').open('a') as output:
                output.write(f'{time.time():.0f} retry: {type(exc).__name__}: {exc}\n')
        time.sleep(1.5)
