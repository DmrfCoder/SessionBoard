"""Board turns on Antigravity over the Agent Client Protocol (`agy acp`, JSON-RPC 2.0 on stdio).

Replaces `agy -p` for board-started turns (decisions.md D7): `agy -p` cannot hand
permission requests to the board, and on the owner's current network it is
stopped by the eligibility check, while `agy acp` is not. Message formats and
tier mapping follow docs/design/approval-feasibility.md 4.1 (A1-A8); the
interface and the comparison with ``CliTurnRunner`` are in
docs/design/approvals.md.

One ``AcpTurnRunner`` drives one turn in a background thread:

    initialize -> session/new | session/resume (| session/load) -> session/set_mode
    -> session/set_model (-> session/set_config_option thought_level) -> session/prompt
    ... session/update (text, tools, usage), session/request_permission (tickets) ...
    <- session/prompt result {stopReason, usage}

Tier mapping: ask = mode `default`; auto_edit = mode `accept-edits` (the agent
approves edits inside the workspace itself, so the cwd must be a real path);
turbo = `agy acp --dangerously-skip-permissions` with mode `default`.

Callbacks keep the ``CliTurnRunner`` calling convention:
``on_change(root_session_id, **values)`` with status running/completed/failed,
``on_session_id(native_id, runner)``, ``on_complete(runner)``; attributes
``native_session_id``, ``session_ready``, ``latest_text``, ``detected_model``,
``stream_error``, ``completed``, ``stop_requested``, ``active_turn_id``.
"""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid

import antigravity_launch
import cli_turn_runner

from tatai import identity
from tatai.core import concurrency
from tatai.core.approvals import model as amodel, policy as apolicy, rules as arules

PROTOCOL_VERSION = 1
ENDPOINT = 'antigravity_cli'
CHANNEL = 'agy_acp'
ANTIGRAVITY_SLOT_WAIT_TIMEOUT = 120.0
TIER_MODES = {apolicy.ASK: 'default', apolicy.AUTO_EDIT: 'accept-edits', apolicy.TURBO: 'default'}
# A mode at least as strict as the wanted one, tried when the wanted one is refused.
STRICTER_MODE = {'accept-edits': 'default'}
TOOL_KINDS = {'execute': 'command', 'edit': 'file_change', 'delete': 'file_change', 'move': 'file_change',
              'fetch': 'network'}
SUCCESS_STOP_REASONS = ('end_turn', 'max_tokens', 'max_turn_requests')
WITHDRAWN_TOOL_STATUSES = ('completed', 'failed')
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601

_ORCHESTRATION_TOOL_NAMES = frozenset({
    'tower_dispatch_tasks',
    'tower_submit_result',
    'tower_wait_or_confirm',
    'tower_cancel_or_replan',
    'tower_publish_spec',
    'tower_read_context',
    'tower_update_blackboard',
})
_ORCHESTRATION_MCP_PREFIXES = (
    'mcp__tower_orchestration__',
    'mcp_tower_orchestration__',
    'tower_orchestration/',
    'tower_orchestration:',
)


def _is_orchestration_mcp_tool(tool_call, draft):
    """True only for non-command, non-file-mutating calls targeting Tower's orchestration MCP."""
    if draft['kind'] in ('command', 'file_change'):
        return False
    if any(block.get('type') == 'diff' for block in tool_call.get('content') or () if isinstance(block, dict)):
        return False
    raw_name = tool_call.get('name') if isinstance(tool_call.get('name'), str) else ''
    name = raw_name.strip() or str(draft.get('tool') or '').strip()
    for prefix in _ORCHESTRATION_MCP_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name in _ORCHESTRATION_TOOL_NAMES

STOPPED_ERROR = '这条追问已在看板上停止，没有执行完'
DENY_STOPPED_ERROR = '已在看板上拒绝这次操作并停止这一轮'
PROCESS_GONE_REASON = 'Antigravity 进程已退出，请重新发起'


class AcpError(RuntimeError):
    """The agent answered a request with a JSON-RPC error, or the connection ended."""

    def __init__(self, message, code=None, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


def build_acp_command(tier, *, agy_bin=None, app_data_dir=None, include_default_customizations=True):
    """`[agy, 'acp']`, plus `--dangerously-skip-permissions` for turbo. The binary comes from the
    caller or `antigravity_launch.resolve_agy()`; never hard-coded."""
    if tier not in TIER_MODES:
        raise ValueError('不支持的权限档位')
    agy = agy_bin or antigravity_launch.resolve_agy()
    if not agy:
        raise RuntimeError('本机没有找到 agy 命令行')
    command = [agy, 'acp']
    if tier == apolicy.TURBO:
        command.append('--dangerously-skip-permissions')
    if app_data_dir:
        command.extend(['--app-data-dir', str(app_data_dir)])
    if include_default_customizations is False:
        command.append('--include-default-customizations=false')
    return command


def _error_text(error):
    if not isinstance(error, dict):
        return str(error)[:300]
    text = error.get('message') or 'error'
    data = error.get('data')
    if isinstance(data, str) and data.strip():
        text += ': ' + data.strip()
    elif isinstance(data, dict) and isinstance(data.get('message'), str):
        text += ': ' + data['message']
    return amodel.clean_line(text, 600)


class _Connection:
    """JSON-RPC over the agent's stdin/stdout. Everything the agent sends (responses included) goes
    to `inbox` in arrival order, so the runner thread sees updates that precede a response before
    the response itself."""

    def __init__(self, proc, trace=None):
        self.proc = proc
        self.trace = trace
        self.inbox = queue.Queue()
        self.closed = threading.Event()
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        self._next_id = 0
        threading.Thread(target=self._read, daemon=True, name='acp-reader').start()

    def _trace(self, direction, msg):
        if self.trace is not None:
            try:
                self.trace(direction, msg)
            except Exception:
                pass

    def _read(self):
        try:
            for raw in self.proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = None
                if not isinstance(msg, dict):
                    self._trace('in-malformed', line[:2000])
                    self.inbox.put(('malformed', line[:300]))
                    continue
                self._trace('in', msg)
                self.inbox.put(('response' if 'method' not in msg and 'id' in msg else 'message', msg))
        except (OSError, ValueError):
            pass
        finally:
            self.closed.set()
            self.inbox.put(('eof', None))

    def send(self, msg):
        msg = dict(msg, jsonrpc='2.0')
        data = json.dumps(msg, ensure_ascii=False) + '\n'
        with self._send_lock:
            if self.closed.is_set() or self.proc.stdin is None:
                raise AcpError('agy acp 连接已断开')
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise AcpError('写入 agy acp 失败：%s' % exc)
        self._trace('out', msg)

    def request(self, method, params):
        """Send a request; returns its id (the runner thread waits for the response in `inbox`)."""
        with self._lock:
            self._next_id += 1
            rid = self._next_id
        self.send({'id': rid, 'method': method, 'params': params})
        return rid

    def notify(self, method, params):
        self.send({'method': method, 'params': params})

    def respond(self, rid, result):
        self.send({'id': rid, 'result': result})

    def respond_error(self, rid, code, message):
        self.send({'id': rid, 'error': {'code': code, 'message': message}})

    def close_stdin(self):
        with self._send_lock:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except (OSError, ValueError):
                pass


class AcpTurnRunner:
    """One board turn on Antigravity through `agy acp`, with permission requests turned into tickets."""

    provider = 'antigravity'

    def __init__(
        self,
        *,
        root_session_id,
        cwd,
        prompt,
        tier=apolicy.TURBO,
        target_native_id=None,
        resume_fallback_prompt=None,
        model=None,
        effort=None,
        extra_dirs=(),
        agy_bin=None,
        app_data_dir=None,
        include_default_customizations=True,
        ephemeral=False,
        command=None,
        env=None,
        turn_id=None,
        data_dir=None,
        store=None,
        endpoint=ENDPOINT,
        ticket_ttl=None,
        on_change=None,
        on_session_id=None,
        on_complete=None,
        popen=None,
        trace=None,
        setup_timeout=120.0,
        cancel_grace=5.0,
        exit_grace=3.0,
        clean_prompt='',
        read_only=False,
        read_only_tool_denial=None,
        lane=concurrency.LANE_PRIORITY,
        slot_wait_timeout=None,
        orchestration_mcp_env=None,
    ):
        if tier not in TIER_MODES:
            raise ValueError('不支持的权限档位')
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError('prompt')
        self.orchestration_mcp_env = dict(orchestration_mcp_env or {})
        self.read_only = bool(read_only)
        self.read_only_tool_denial = read_only_tool_denial
        self.clean_prompt = clean_prompt
        self.lane = concurrency.normalize_lane(lane, default=concurrency.LANE_PRIORITY)
        self.slot_wait_timeout = (
            ANTIGRAVITY_SLOT_WAIT_TIMEOUT if slot_wait_timeout is None else float(slot_wait_timeout)
        )
        self._slot_lease = None
        effective_tier = apolicy.ASK if self.read_only else tier
        if not self.read_only and tier != apolicy.TURBO and store is None:
            # Without a ticket store nobody could answer the agent's permission requests.
            raise ValueError('ask / auto_edit 档需要审批票据库')
        cli_turn_runner.validate_model_effort('antigravity', model, effort)
        self.root_session_id = root_session_id
        self.cwd = cwd
        self.prompt = prompt.strip()
        self.tier = tier
        self.target_native_id = target_native_id
        self.resume_fallback_prompt = resume_fallback_prompt.strip() if isinstance(resume_fallback_prompt, str) and resume_fallback_prompt.strip() else None
        self.model = model
        self.effort = effort
        self.extra_dirs = [str(d) for d in (extra_dirs or ()) if d]
        self.command = list(command) if command else build_acp_command(
            effective_tier, agy_bin=agy_bin, app_data_dir=app_data_dir,
            include_default_customizations=include_default_customizations,
        )
        self.env = env if env is not None else cli_turn_runner.clean_cli_env(
            provider='antigravity', root_session_id=root_session_id,
        )
        if ephemeral and env is None:
            for key in identity.RUNNER_IDENTITY_ENV_KEYS:
                self.env.pop(key, None)
            self.env.update(TOWER_IGNORE_SESSION='1', SESSION_BOARD_IGNORE='1', LARKAI_HOOK_BRIDGE_DISABLED='1')
        self.active_turn_id = turn_id or 'antigravity-' + uuid.uuid4().hex[:12]
        self.data_dir = Path(data_dir) if data_dir else None
        self.store = store
        self.endpoint = endpoint
        self.ticket_ttl = ticket_ttl
        self.on_change = on_change or (lambda *a, **k: None)
        self.on_session_id = on_session_id
        self.on_complete = on_complete
        self._popen = popen or subprocess.Popen
        self.trace = trace
        self.setup_timeout = float(setup_timeout)
        self.cancel_grace = float(cancel_grace)
        self.exit_grace = float(exit_grace)

        # Same public state as CliTurnRunner.
        self.native_session_id = target_native_id
        self.process = None
        self.completed = False
        self.stop_requested = threading.Event()
        self.session_ready = threading.Event()
        if self.native_session_id:
            self.session_ready.set()
        self.latest_text = ''
        self.detected_model = None
        self.stream_error = None

        # ACP-specific results.
        self.real_cwd = None
        self.agent_info = {}
        self.agent_capabilities = {}
        self.session_mode = None
        self.mode_fallback = None
        self.effort_applied = None
        self.resumed = False
        self.resume_failed = False
        self.resume_error = None
        self.stop_reason = None
        self.usage = None
        self.context_usage = None
        self.title = None
        self.full_text = ''
        self.tool_calls = {}
        self.tickets = []
        self.auto_approvals = []
        self.protocol_errors = []
        self.notes = []
        self.denied_and_stopped = False
        self.returncode = None

        self._conn = None
        self._lock = threading.Lock()
        self._segments = ['']
        self._open_requests = {}  # agent JSON-RPC id -> {'ticket_id', 'tool_call_id', 'options'}
        self._prompt_sent = False
        self._finished = threading.Event()
        self._stderr = []
        self._last_ping = 0.0
        self._session_established = False

    # -- session id (same contract as CliTurnRunner) ----------------------
    def _notify_session_id(self, native_id, *, replace=False):
        with self._lock:
            if self.native_session_id is not None and self.native_session_id != native_id and not replace:
                return False
            changed = self.native_session_id != native_id
            self.native_session_id = native_id
        if changed and self.on_session_id is not None:
            try:
                self.on_session_id(native_id, self)
            except Exception:
                pass
        self.session_ready.set()
        return True

    def bind_external_native_id(self, native_id):
        """Hooks may report the conversation id first (SessionStart); same as CliTurnRunner."""
        if isinstance(native_id, str) and cli_turn_runner.UUID_RE.fullmatch(native_id):
            return self._notify_session_id(native_id.lower())
        return False

    @property
    def acp_session_id(self):
        return self.native_session_id if self._session_established else None

    # -- process -----------------------------------------------------------
    def _terminate_process_group(self):
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        pid = getattr(proc, 'pid', None)
        for sig, wait_s in ((signal.SIGINT, 0.6), (signal.SIGTERM, 1.2), (signal.SIGKILL, 0.5)):
            if proc.poll() is not None:
                return
            try:
                if isinstance(pid, int) and pid > 0:
                    os.killpg(pid, sig)
                else:
                    proc.terminate() if sig != signal.SIGKILL else proc.kill()
            except ProcessLookupError:
                return
            except OSError:
                try:
                    proc.terminate() if sig != signal.SIGKILL else proc.kill()
                except OSError:
                    return
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return
                time.sleep(0.05)

    def _drain_stderr(self, stream):
        try:
            while True:
                chunk = stream.readline()
                if not chunk:
                    break
                self._stderr.append(chunk)
                if len(self._stderr) > 80:
                    self._stderr.pop(0)
        except (OSError, ValueError):
            pass

    # -- stop --------------------------------------------------------------
    def interrupt(self):
        """Stop the turn: `session/cancel` (the agent withdraws pending requests and returns
        `stopReason: cancelled`); the process group is killed if it does not finish in time."""
        if self.completed:
            return False
        self.stop_requested.set()
        concurrency.antigravity_limiter().notify_all()
        threading.Thread(target=self._stop, daemon=True, name='acp-runner-stop').start()
        return True

    def _stop(self):
        if self._prompt_sent and self._conn is not None and not self._conn.closed.is_set():
            self._cancel_turn(amodel.REASON_STOPPED)
            if self._finished.wait(self.cancel_grace):
                return
        self._terminate_process_group()

    def _cancel_turn(self, reason):
        """Send `session/cancel`, then answer every open permission request with `cancelled`
        (ACP requires both) and supersede their tickets."""
        with self._lock:
            open_requests, self._open_requests = self._open_requests, {}
        conn = self._conn
        if conn is not None and self.acp_session_id:
            try:
                conn.notify('session/cancel', {'sessionId': self.acp_session_id})
            except AcpError:
                pass
            for rid in open_requests:
                try:
                    conn.respond(rid, {'outcome': {'outcome': 'cancelled'}})
                except AcpError:
                    pass
        if self.store is not None:
            for item in open_requests.values():
                self.store.supersede(item['ticket_id'], reason)

    # -- message handling --------------------------------------------------
    def _handle(self, item):
        kind, msg = item
        if kind == 'malformed':
            self._protocol_error('无法解析的输出：' + amodel.clean_line(msg, 200))
            return
        if kind == 'response':
            return  # a response nobody waits for (e.g. after a timeout)
        method = msg.get('method')
        if 'id' in msg:
            if method == 'session/request_permission':
                self._on_permission(msg)
            else:
                # The board declares no fs / terminal capabilities; refuse anything else.
                try:
                    self._conn.respond_error(msg['id'], METHOD_NOT_FOUND, 'unsupported by the board')
                except AcpError:
                    pass
            return
        if method == 'session/update':
            self._on_update(msg.get('params') if isinstance(msg.get('params'), dict) else {})

    def _protocol_error(self, text):
        if len(self.protocol_errors) < 20:
            self.protocol_errors.append(text)

    def _ping(self, force=False):
        now = time.monotonic()
        if self.root_session_id and (force or now - self._last_ping >= 0.4):
            self._last_ping = now
            self.on_change(self.root_session_id, status='running', turn_id=self.active_turn_id,
                           model=self.detected_model)

    def _on_update(self, params):
        if params.get('sessionId') and self.native_session_id and params['sessionId'] != self.native_session_id:
            return
        update = params.get('update') if isinstance(params.get('update'), dict) else {}
        kind = update.get('sessionUpdate')
        if kind == 'agent_message_chunk':
            content = update.get('content') if isinstance(update.get('content'), dict) else {}
            text = content.get('text') if content.get('type') == 'text' else None
            if isinstance(text, str) and self._prompt_sent:
                with self._lock:
                    self._segments[-1] += text
                    self.full_text = (self.full_text + text)[-40000:]
                    last = next((s for s in reversed(self._segments) if s.strip()), '')
                    self.latest_text = last.strip()[-8000:]
        elif kind in ('tool_call', 'tool_call_update'):
            self._on_tool(update)
        elif kind == 'usage_update':
            if isinstance(update.get('used'), int):
                self.context_usage = {'used': update.get('used'), 'size': update.get('size')}
        elif kind == 'session_info_update':
            if isinstance(update.get('title'), str):
                self.title = amodel.clean_line(update['title'], 200)
        elif kind == 'current_mode_update':
            if isinstance(update.get('currentModeId'), str):
                self.session_mode = update['currentModeId']
        self._ping()

    def _on_tool(self, update):
        call_id = update.get('toolCallId')
        if not isinstance(call_id, str):
            return
        status = update.get('status')
        with self._lock:
            entry = self.tool_calls.setdefault(call_id, {})
            entry.update({k: update.get(k) for k in ('name', 'kind', 'title', 'status') if update.get(k) is not None})
            if update.get('sessionUpdate') == 'tool_call' and self._segments[-1].strip():
                self._segments.append('')  # text after a tool call starts a new message
            withdrawn = []
            if status in WITHDRAWN_TOOL_STATUSES:
                for rid, item in list(self._open_requests.items()):
                    if item['tool_call_id'] == call_id:
                        withdrawn.append(self._open_requests.pop(rid))
        for item in withdrawn:
            # The agent settled the tool before the board answered: the request is gone.
            if self.store is not None:
                self.store.supersede(item['ticket_id'], amodel.REASON_WITHDRAWN)

    # -- permissions -------------------------------------------------------
    def _ticket_draft(self, tool_call):
        raw = tool_call.get('rawInput') if isinstance(tool_call.get('rawInput'), dict) else {}
        acp_kind = tool_call.get('kind')
        kind = TOOL_KINDS.get(acp_kind, 'other')
        name = tool_call.get('name') if isinstance(tool_call.get('name'), str) else (acp_kind or '')
        cwd = raw.get('Cwd') if isinstance(raw.get('Cwd'), str) and raw.get('Cwd') else self.real_cwd
        command = raw.get('CommandLine') if isinstance(raw.get('CommandLine'), str) else None
        files, seen = [], set()
        for block in tool_call.get('content') or ():
            if isinstance(block, dict) and block.get('type') == 'diff' and isinstance(block.get('path'), str):
                old = block.get('oldText')
                files.append({'path': block['path'], 'change': 'add' if old is None else 'update',
                              'new_text': block.get('newText'), 'old_text': old})
                seen.add(block['path'])
        for loc in tool_call.get('locations') or ():
            if isinstance(loc, dict) and isinstance(loc.get('path'), str) and loc['path'] not in seen:
                if kind == 'file_change':
                    files.append({'path': loc['path'], 'change': 'delete' if acp_kind == 'delete' else 'update'})
                seen.add(loc['path'])
        if kind == 'file_change' and acp_kind == 'delete':
            for item in files:
                item['change'] = 'delete'
        if kind == 'command' and command:
            title = command
        elif files:
            title = files[0]['path']
        else:
            title = tool_call.get('title') or name
        return {
            'session_id': self.root_session_id or self.native_session_id or 'antigravity',
            'turn_id': self.active_turn_id,
            'endpoint': self.endpoint,
            'kind': kind,
            'tool': name,
            'title': title,
            'summary': raw.get('toolSummary') or '',
            'detail': {'command': command, 'cwd': cwd, 'files': files, 'raw': raw or tool_call},
        }

    def _on_permission(self, msg):
        rid = msg['id']
        params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
        tool_call = params.get('toolCall') if isinstance(params.get('toolCall'), dict) else {}
        option_ids = {}
        for opt in params.get('options') or ():
            if isinstance(opt, dict) and isinstance(opt.get('optionId'), str) and opt.get('kind') not in option_ids:
                option_ids[opt.get('kind')] = opt['optionId']
        if self.stop_requested.is_set():
            self._send_outcome(rid, {'outcome': 'cancelled'})
            return
        if self.read_only:
            denial = '只读工作流工具策略暂不可用'
            draft = self._ticket_draft(tool_call) if (self.read_only_tool_denial or self.orchestration_mcp_env) else None
            if draft and self.orchestration_mcp_env and _is_orchestration_mcp_tool(tool_call, draft):
                oid = option_ids.get('allow_once')
                self._send_outcome(rid, {'outcome': 'selected', 'optionId': oid} if oid else {'outcome': 'cancelled'})
                self.notes.append('只读策略已放行编排控制面工具调用')
                return
            if draft and draft['kind'] != 'file_change' and not any(
                    block.get('type') == 'diff' for block in tool_call.get('content') or () if isinstance(block, dict)):
                try:
                    native_tool = 'run_command' if draft['kind'] == 'command' else draft['tool']
                    denial = self.read_only_tool_denial(self.root_session_id, self.native_session_id,
                                                       native_tool, draft['detail']['raw'])
                except Exception:
                    pass
            oid = option_ids.get('reject_once' if denial else 'allow_once')
            self._send_outcome(rid, {'outcome': 'selected', 'optionId': oid} if oid else {'outcome': 'cancelled'})
            self.notes.append('只读策略已拒绝工具调用' if denial else '只读策略已允许本次工具调用')
            return
        if self.store is None:
            # Turbo without a ticket store (the turn runs with --dangerously-skip-permissions and the
            # agent still asked): approve once, which is what turbo means; never "always".
            oid = option_ids.get('allow_once')
            self._send_outcome(rid, {'outcome': 'selected', 'optionId': oid} if oid else {'outcome': 'cancelled'})
            self.notes.append('turbo 档下仍收到权限请求，已按免授权放行一次')
            return
        draft = self._ticket_draft(tool_call)
        if self.orchestration_mcp_env and _is_orchestration_mcp_tool(tool_call, draft) and option_ids.get('allow_once'):
            self._send_outcome(rid, {'outcome': 'selected', 'optionId': option_ids['allow_once']})
            self.auto_approvals.append({'tool_call_id': tool_call.get('toolCallId'), 'cause': 'orchestration_mcp'})
            return
        auto = self.store.auto_resolve(draft, tier=self.tier)
        if auto is not None and option_ids.get('allow_once'):
            self._send_outcome(rid, {'outcome': 'selected', 'optionId': option_ids['allow_once']})
            self.auto_approvals.append({'tool_call_id': tool_call.get('toolCallId'), 'cause': auto['cause']})
            return
        remember = arules.rule_for_request(draft)
        decisions = []
        if option_ids.get('allow_once'):
            decisions.append(amodel.ALLOW_ONCE)
        # allow_always is not offered by agy 1.5.14 (A1-A8, unverified whether it ever is); when it is,
        # it is used as the host-native form of allow_session, otherwise the board remembers the rule.
        if option_ids.get('allow_always') or (remember and option_ids.get('allow_once')):
            decisions.append(amodel.ALLOW_SESSION)
        if option_ids.get('reject_once'):
            decisions.append(amodel.DENY)
        decisions.append(amodel.DENY_AND_STOP)  # session/cancel, always possible
        host_ref = {'rpc_id': rid, 'tool_call_id': tool_call.get('toolCallId'), 'options': option_ids,
                    'acp_session_id': params.get('sessionId') or self.native_session_id}
        with self._lock:
            # Registered before the ticket exists so an instant decision finds it.
            self._open_requests[rid] = {'ticket_id': None, 'tool_call_id': tool_call.get('toolCallId'),
                                        'options': option_ids}
        ticket = self.store.open(
            session_id=draft['session_id'], turn_id=draft['turn_id'], endpoint=self.endpoint, channel=CHANNEL,
            kind=draft['kind'], tool=draft['tool'], title=draft['title'], summary=draft['summary'],
            detail=draft['detail'], risk=None, options=decisions, host_ref=host_ref, remember=remember,
            resumable=False, ttl=self.ticket_ttl, on_decide=lambda res, rid=rid: self._answer(rid, res),
        )
        with self._lock:
            still_open = rid in self._open_requests
            if still_open:
                self._open_requests[rid]['ticket_id'] = ticket['id']
            self.tickets.append(ticket['id'])
        if not still_open:
            # The turn was cancelled while the ticket was being opened.
            self.store.supersede(ticket['id'], amodel.REASON_STOPPED)
        self._ping(force=True)

    def _send_outcome(self, rid, outcome):
        try:
            self._conn.respond(rid, {'outcome': outcome})
        except AcpError:
            pass

    def _answer(self, rid, resolution):
        """Ticket callback (runs in the deciding thread): send the decision back to the agent."""
        with self._lock:
            item = self._open_requests.get(rid)
        if item is None:
            raise RuntimeError('权限请求已失效')
        decision = resolution.decision
        if decision == amodel.DENY_AND_STOP:
            self.denied_and_stopped = True
            self.stop_requested.set()
            self._cancel_turn(amodel.REASON_STOPPED)
            return
        options = item['options']
        if decision == amodel.ALLOW_ONCE:
            oid = options.get('allow_once')
        elif decision == amodel.ALLOW_SESSION:
            oid = options.get('allow_always') or options.get('allow_once')
        else:  # deny / deny_with_message (ACP carries no message) / expiry
            oid = options.get('reject_once')
        with self._lock:
            self._open_requests.pop(rid, None)
        if oid is None:
            # No matching option (e.g. expiry where the agent offered no reject): stop the turn instead.
            self.denied_and_stopped = True
            self.stop_requested.set()
            self._cancel_turn(amodel.REASON_STOPPED)
            return
        self._conn.respond(rid, {'outcome': {'outcome': 'selected', 'optionId': oid}})

    def _drop_open_requests(self, state, reason):
        with self._lock:
            open_requests, self._open_requests = self._open_requests, {}
        if self.store is None:
            return
        for item in open_requests.values():
            if item['ticket_id']:
                if state == amodel.CANCELLED:
                    self.store.cancel(item['ticket_id'], reason)
                else:
                    self.store.supersede(item['ticket_id'], reason)

    # -- requests ----------------------------------------------------------
    def _await(self, rid, timeout):
        """Wait for the response to request `rid`, handling in order everything the agent sends first."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise AcpError('agy acp 没有及时响应')
            try:
                item = self._conn.inbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if item[0] == 'eof':
                self._conn.inbox.put(item)  # later waits see the end too
                raise AcpError('agy acp 连接已断开')
            if item[0] == 'response' and item[1].get('id') == rid:
                response = item[1]
                break
            self._handle(item)
        if 'error' in response:
            err = response.get('error') or {}
            raise AcpError(_error_text(err), err.get('code') if isinstance(err, dict) else None,
                           err.get('data') if isinstance(err, dict) else None)
        result = response.get('result')
        return result if isinstance(result, dict) else {}

    def _call(self, method, params, timeout=None):
        return self._await(self._conn.request(method, params), self.setup_timeout if timeout is None else timeout)

    def _check_stop(self):
        if self.stop_requested.is_set():
            raise _Stopped()

    # -- setup -------------------------------------------------------------
    def _open_session(self):
        caps = self.agent_capabilities
        session_caps = caps.get('sessionCapabilities') or caps.get('session_capabilities') or {}
        base = {'cwd': self.real_cwd, 'mcpServers': []}
        if self.orchestration_mcp_env:
            script = str(Path(__file__).resolve().parents[3] / 'scripts/tower_orchestration_mcp.py')
            base['mcpServers'] = [{'name': 'tower_orchestration', 'command': sys.executable,
                                  'args': ['-B', script], 'env': [
                                      {'name': str(k), 'value': str(v)}
                                      for k, v in self.orchestration_mcp_env.items()]}]
        extra = [os.path.realpath(d) for d in self.extra_dirs if os.path.isabs(d)]
        if extra and 'additionalDirectories' in session_caps:
            base['additionalDirectories'] = extra  # parameter name per ACP; unverified on agy
        elif extra:
            self.notes.append('agy acp 未声明 additionalDirectories，附加目录未传入')

        def call_with_dirs(method, params):
            params = dict(params)
            while True:
                try:
                    return self._call(method, params)
                except AcpError as exc:
                    if exc.code != INVALID_PARAMS:
                        raise
                    if 'additionalDirectories' in params:
                        self.notes.append('agy acp 拒绝 additionalDirectories，已去掉后重试')
                        params.pop('additionalDirectories')
                    elif params.get('mcpServers'):
                        self.notes.append('agy acp 拒绝按次 MCP 配置，已降级为空工具配置')
                        params['mcpServers'] = []
                        base['mcpServers'] = []
                    else:
                        raise

        if self.target_native_id:
            errors = []
            attempts = []
            if 'resume' in session_caps:
                attempts.append('session/resume')
            if caps.get('loadSession') or caps.get('load_session') or 'load' in session_caps:
                attempts.append('session/load')
            for method in attempts:
                self._check_stop()
                try:
                    result = call_with_dirs(method, dict(base, sessionId=self.target_native_id))
                except AcpError as exc:
                    errors.append('%s：%s' % (method, exc))
                    continue
                self.resumed = True
                self._session_established = True
                sid = result.get('sessionId') if isinstance(result.get('sessionId'), str) else self.target_native_id
                self._notify_session_id(sid, replace=True)
                return result
            # Unverified (approval-feasibility.md 7): whether ACP can resume conversations created by
            # `agy -p` or the interactive CLI. Fall back to a new session only when the caller gave a
            # handoff prompt for it; otherwise fail with the reason.
            self.resume_failed = True
            self.resume_error = '；'.join(errors) or 'agy acp 不支持恢复会话'
            if self.resume_fallback_prompt is None:
                raise AcpError('无法通过 ACP 恢复这个 Antigravity 会话（%s）' % self.resume_error)
            # Clear the stale resume target before calling `session/new` so early hooks
            # from the freshly created conversation bind cleanly instead of looking like
            # an unmapped subagent against the old native ID.
            with self._lock:
                self.native_session_id = None
            self.prompt = self.resume_fallback_prompt
            self.notes.append('恢复会话失败，已新建会话并带上交接内容')
        self._check_stop()
        result = call_with_dirs('session/new', base)
        sid = result.get('sessionId')
        if not isinstance(sid, str) or not sid:
            raise AcpError('session/new 没有返回会话 ID')
        self._session_established = True
        self._notify_session_id(sid, replace=bool(self.target_native_id))
        return result

    def _configure(self, session):
        sid = self.native_session_id
        modes = session.get('modes') if isinstance(session.get('modes'), dict) else {}
        available = [m.get('id') for m in modes.get('availableModes') or () if isinstance(m, dict)]
        wanted = TIER_MODES[apolicy.ASK if self.read_only else self.tier]
        candidates = [wanted] + ([STRICTER_MODE[wanted]] if wanted in STRICTER_MODE else [])
        last_error = None
        for mode in candidates:
            if available and mode not in available:
                last_error = '会话不提供 %s 模式' % mode
                continue
            self._check_stop()
            try:
                self._call('session/set_mode', {'sessionId': sid, 'modeId': mode})
            except AcpError as exc:
                last_error = str(exc)
                continue
            self.session_mode = mode
            if mode != wanted:
                self.mode_fallback = mode
                self.notes.append('%s 模式不可用，改用更严格的 %s 模式' % (wanted, mode))
            break
        else:
            # Never run a turn in a mode looser than the tier asks for.
            raise AcpError('无法设置会话模式 %s（%s）' % (wanted, last_error))

        models = session.get('models') if isinstance(session.get('models'), dict) else {}
        if self.model:
            self._check_stop()
            try:
                self._call('session/set_model', {'sessionId': sid, 'modelId': self.model})
            except AcpError as exc:
                raise AcpError('设置模型 %s 失败（%s）' % (self.model, exc))
            self.detected_model = self.model
        elif isinstance(models.get('currentModelId'), str):
            self.detected_model = models['currentModelId']

        if self.effort:
            self.effort_applied = False
            options = session.get('configOptions') if isinstance(session.get('configOptions'), list) else []
            level = next((o for o in options if isinstance(o, dict) and o.get('category') == 'thought_level'), None)
            values = [v.get('value') for v in (level or {}).get('options') or () if isinstance(v, dict)]
            if level and self.effort in values:
                # Unverified on agy: session/set_config_option (it advertises the option in configOptions).
                try:
                    self._call('session/set_config_option',
                               {'sessionId': sid, 'configId': level.get('id'), 'value': self.effort})
                    self.effort_applied = True
                except AcpError as exc:
                    self.notes.append('设置思考深度失败：%s' % exc)
            else:
                self.notes.append('agy acp 不提供思考深度 %s，按模型默认' % self.effort)

    def _release_slot(self):
        lease = self._slot_lease
        if lease is not None:
            self._slot_lease = None
            lease.release()

    # -- main --------------------------------------------------------------
    def run(self):
        result = None
        failure = None
        try:
            if not self.cwd or not os.path.isdir(str(self.cwd)):
                raise AcpError('工作目录不存在：%s' % self.cwd)
            # Antigravity resolves symlinks itself; an unresolved cwd makes workspace files look
            # outside the workspace (A2), so always pass the real path.
            self.real_cwd = os.path.realpath(str(self.cwd))
            self._slot_lease = concurrency.acquire_slot(
                'antigravity',
                lane=self.lane,
                cancel_event=self.stop_requested,
                timeout=self.slot_wait_timeout,
                progress_aware=True,
            )
            self.process = self._popen(
                self.command, cwd=self.real_cwd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1,
                start_new_session=True,
            )
            if self.stop_requested.is_set():
                raise _Stopped()
            if self.root_session_id:
                self.on_change(self.root_session_id, status='running', error=None, turn_id=self.active_turn_id)
            threading.Thread(target=self._drain_stderr, args=(self.process.stderr,), daemon=True).start()
            self._conn = _Connection(self.process, self.trace)

            init = self._call('initialize', {
                'protocolVersion': PROTOCOL_VERSION,
                'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
            })
            self.agent_capabilities = init.get('agentCapabilities') if isinstance(init.get('agentCapabilities'), dict) else {}
            self.agent_info = init.get('agentInfo') if isinstance(init.get('agentInfo'), dict) else {}
            self._check_stop()
            session = self._open_session()
            self._configure(session)
            self._check_stop()
            prompt_id = self._conn.request('session/prompt', {
                'sessionId': self.native_session_id, 'prompt': [{'type': 'text', 'text': self.prompt}],
            })
            self._prompt_sent = True
            self._ping(force=True)
            result = self._await(prompt_id, None)
            self.stop_reason = result.get('stopReason')
            if isinstance(result.get('usage'), dict):
                self.usage = result['usage']
        except (concurrency.SlotCancelledError, _Stopped):
            failure = None
        except concurrency.SlotTimeoutError as exc:
            failure = str(exc)
        except AcpError as exc:
            failure = str(exc)
        except Exception as exc:  # spawn failures and the like
            failure = str(exc) or type(exc).__name__
        finally:
            self._finished.set()
            self.session_ready.set()
        try:
            self._finish(result, failure)
        finally:
            self._release_slot()

    def _finish(self, result, failure):
        process_gone = self._conn is not None and self._conn.closed.is_set()
        self._drop_open_requests(amodel.CANCELLED if process_gone and result is None else amodel.SUPERSEDED,
                                 PROCESS_GONE_REASON if process_gone and result is None else amodel.REASON_TURN_ENDED)
        try:
            self._shutdown()
        finally:
            self._release_slot()
        self.completed = True
        if self.stop_requested.is_set():
            if self.root_session_id:
                self.on_change(self.root_session_id, status='failed', stopped=True,
                               error=DENY_STOPPED_ERROR if self.denied_and_stopped else STOPPED_ERROR)
            return
        if failure is None and result is not None and self.stop_reason not in SUCCESS_STOP_REASONS:
            failure = {'refusal': '模型拒绝了这次请求', 'cancelled': 'Antigravity 取消了这一轮'}.get(
                self.stop_reason, 'Antigravity 以未知原因结束这一轮（%s）' % self.stop_reason)
        if failure is None and result is None:
            failure = 'agy acp 异常结束'
        if failure is not None:
            stderr_tail = ''.join(self._stderr).strip()[-600:]
            if process_gone and result is None:
                rc = self.returncode
                failure = stderr_tail or 'Antigravity ACP 进程异常退出（code %s）' % rc
            self.stream_error = failure[:800]
            if self.root_session_id:
                self.on_change(self.root_session_id, status='failed', error=self.stream_error)
            return
        if self.on_complete is not None:
            try:
                self.on_complete(self)
            except Exception:
                pass
        if self.root_session_id:
            self.on_change(self.root_session_id, status='completed', error=None, model=self.detected_model)
        if self.data_dir is not None:
            try:
                cli_turn_runner.antigravity_statusline.trigger_background_sample(self.data_dir)
            except Exception:
                pass

    def _shutdown(self):
        proc = self.process
        if proc is None:
            return
        if self._conn is not None:
            self._conn.close_stdin()
        elif proc.stdin is not None:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
        deadline = time.monotonic() + self.exit_grace
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            self._terminate_process_group()
        try:
            self.returncode = proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.returncode = None
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def start(self):
        threading.Thread(
            target=self.run, daemon=True,
            name='acp-antigravity-%s' % (self.root_session_id or 'new')[:8],
        ).start()
        return self

    def pending_tickets(self):
        with self._lock:
            return [item['ticket_id'] for item in self._open_requests.values() if item['ticket_id']]


class _Stopped(Exception):
    pass
