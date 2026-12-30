"""Feishu direct-channel runtime service wired into :class:`~tatai.core.board.Board`.

Responsibilities:
- Manage :class:`FeishuApiClient`, :class:`FeishuChannel` and :class:`LongConnectionClient`
  lifecycles according to ``<DATA_DIR>/feishu-settings.json`` (disabled by default: zero network
  connections until explicitly enabled).
- Subscribe to ``board.approvals`` for real-time two-way approval card delivery and sync
  (Feishu clicks decide via ``ApprovalStore.decide(..., decided_by={'via': 'feishu', ...})`` and
  update cards inline within 2.5 s; local/remote/expired/cancelled decisions PATCH the Feishu card).
- Observe session completions, errors and pending structured questions (Claude / Antigravity /
  Codex) with category/endpoint/project filtering, initial seed of existing sessions (no old
  completion flood), 10-minute card folding (``superseded=True``), and interactive question-card
  answering + board-side sync.
- Generate direct deep links: ``https://<relay-host>/?task=<sid>`` when remote relay is enabled,
  falling back to ``http://127.0.0.1:<port>/?task=<sid>``.
- Support ``test-token``, interactive ``test-card`` (including email ``确认是我`` ``open_id``
  capture), manual ``reconnect``, status & setup-step guidance, and lightweight summary snapshots.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import ipaddress
import json
import logging
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import threading
import time
from urllib.parse import quote, urlsplit

import antigravity_followups as antigravity_queue
from app_server_bridge import BridgeError
import claude_followups as claude_queue
import cli_continuations
import observed_sessions

from tatai import paths, storage
from tatai.core import schedule_store, teams
from tatai.core.approvals import model as approval_model, store as approval_store
from tatai.core.followup_state import _clear_settled_followup
from tatai.core.transcripts import read_transcript
from tatai.hosts.antigravity.state import antigravity_waits
from tatai.hosts.claude.state import claude_waits
from tatai.hosts.origins import resolve_session_origin

from ..channel import ActionReply, Delivery, Notice
from . import cards
from .api import FeishuApiClient
from .channel import FeishuChannel, action_from_event, callback_response
from .config import DOMAINS
from .errors import FeishuConfigError, FeishuError, FeishuUnavailable, scrub
from .longconn import LongConnectionClient, websockets_available
from .relay_channel import RelayFeishuChannel
from .settings import (
    CATEGORIES,
    MODES,
    PERSISTED_KEYS,
    UPDATE_KEYS,
    FeishuStorageError,
    SecretStore,
    _OPEN_ID_RE,
    build_feishu_config,
    default_feishu_settings,
    default_secret_store,
    is_operator_allowed,
    load_feishu_settings,
    normalize_recipient,
    public_feishu_settings,
    save_feishu_settings,
    should_notify,
    validate_app_secret,
    validate_feishu_settings,
)

log = logging.getLogger('tatai.integrations.feishu')

STATE_NAMESPACE = 'direct_v1'
MERGE_SECONDS = 10 * 60
DEFAULT_SCAN_INTERVAL = 2.0
DEFAULT_EVENT_COALESCE_INTERVAL = 0.5
IDLE_SCAN_INTERVAL = 15.0
TEST_CARD_TTL = 30 * 60
MAX_APPROVAL_HISTORY = 200
MAX_COMPLETION_KEYS = 500
MAX_COMPLETION_CARDS = 200
MAX_TEST_CARDS = 20
_DISPLAY_ONLY_SESSION_EVENTS = frozenset({
    'app_unread', 'unread', 'project_root', 'model', 'effort',
    'context_tokens', 'context_window', 'last_turn_tokens', 'total_tokens',
    'last_turn_duration_ms', 'view_ts',
})

HOST_LABELS = {
    'claude': 'Claude',
    'codex': 'Codex',
    'antigravity': 'Antigravity',
    'trae': 'TRAE',
}

_DEPLOY_CALLBACK_REASON_TEXT = {
    'user_canceled': '用户已取消自动回调。',
    'model_canceled': '已按用户要求取消自动回调。',
    'dispatch_error': '自动回调派发失败。',
    'newer_deploy_batch': '自动回调已由更新的部署批次接替。',
    'human_takeover': '用户已发送新消息接管会话，旧回调已作废。',
}


def _deploy_notice_key(sid, notice):
    if not isinstance(notice, dict) or not notice.get('batch_id') or notice.get('batch_state') not in {'settled', 'blocked'}:
        return None
    callback = notice.get('callback_state')
    if callback not in {'canceled', 'failed'} and not (callback == 'superseded' and notice['batch_state'] == 'blocked'):
        return None
    at = notice.get('at')
    if not isinstance(at, (int, float)) or isinstance(at, bool) or at <= 0:
        return None
    return json.dumps((sid, notice['batch_id'], notice['batch_state'], callback), separators=(',', ':'))


def _is_loopback_host(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def board_home_url(board, *, allow_loopback=False):
    """Build the Tower dashboard home URL (without ?task=) when remote relay is enabled."""
    relay = None
    relay_fn = getattr(board, 'relay_settings', None)
    if callable(relay_fn):
        try:
            relay = relay_fn()
        except Exception:
            relay = None
    if isinstance(relay, dict) and relay.get('enabled') and isinstance(relay.get('relay_url'), str):
        raw = relay['relay_url'].strip()
        if raw:
            parts = urlsplit(raw)
            scheme = (parts.scheme or '').lower()
            host = (parts.hostname or '').lower()
            if host and not parts.username and not parts.password:
                web_scheme = None
                if scheme in ('wss', 'https'):
                    web_scheme = 'https'
                elif scheme in ('ws', 'http') and _is_loopback_host(host):
                    web_scheme = 'http'
                if web_scheme is not None:
                    try:
                        port = parts.port
                    except ValueError:
                        port = None
                    host_fmt = ('[%s]' % host) if ':' in host else host
                    default_port = 443 if web_scheme == 'https' else 80
                    if port is None or port == default_port:
                        authority = host_fmt
                    else:
                        authority = '%s:%d' % (host_fmt, port)
                    raw_path = (parts.path or '').rstrip('/')
                    if raw_path.endswith('/v1/agent'):
                        raw_path = raw_path[:-len('/v1/agent')]
                    slug = str(relay.get('custom_slug') or '').strip().strip('/')
                    subpath = ('%s/%s' % (raw_path, slug)) if slug else raw_path
                    return '%s://%s%s/' % (web_scheme, authority, subpath)
    if allow_loopback:
        port = getattr(board, 'server_port', None) or paths.PORT
        return 'http://%s:%s/' % (paths.HOST, port)
    return ''


def session_url(board, session_id):
    """Build a direct session URL: relay HTTPS web shell when enabled, else local loopback."""
    sid_q = quote(str(session_id or ''), safe='')
    base = board_home_url(board, allow_loopback=True)
    return '%s?task=%s' % (base, sid_q)


def _card_summary(text, limit=2400):
    """Preserve Markdown structure for rich Feishu Card 2.0 rendering while capping extreme payloads."""
    raw = str(text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not raw:
        return ''
    if len(raw) <= limit:
        return raw
    return raw[:limit]


def _plain_summary(text, limit=760):
    """Readable plain text from a Markdown assistant reply (safe for plain_text consumers)."""
    raw = str(text or '')
    raw = re.sub(r'```.*?(```|$)', '\n（代码略）\n', raw, flags=re.S)
    raw = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', raw)
    raw = re.sub(r'^\s*(?:-{3,}|\*{3,}|_{3,})\s*$', '', raw, flags=re.M)
    raw = re.sub(r'^\s{0,3}(#{1,6}\s+|>\s?|[-*+]\s+)', '', raw, flags=re.M)
    raw = re.sub(r'[`*_~]', '', raw)
    raw = re.sub(r'\n{2,}', '\n', raw).strip()
    return cards.clip(raw, limit)


def _duration_text(ms):
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
        return ''
    seconds = int(round(ms / 1000.0))
    if seconds >= 60:
        return '%d 分 %d 秒' % (seconds // 60, seconds % 60)
    return '%d 秒' % seconds


def _tokens_text(tokens):
    if not isinstance(tokens, (int, float)) or isinstance(tokens, bool) or tokens <= 0:
        return ''
    n = int(round(tokens))
    if n >= 1_000_000:
        return ('%.1fM tok' % (n / 1_000_000.0)).replace('.0M', 'M')
    if n >= 1000:
        return '%dK tok' % int(round(n / 1000.0))
    return '%d tok' % n


_MULTI_CHOICE_RE = re.compile(r'^q(\d+)_o([A-Za-z0-9_.:\-]+)$')


def _host_label(provider=None, endpoint=None):
    if provider in HOST_LABELS:
        return HOST_LABELS[provider]
    ep = str(endpoint or '')
    for prefix, label in cards.HOST_PREFIXES:
        if ep.startswith(prefix):
            return label
    return 'Codex'


def _final_assistant_message(messages):
    for msg in reversed(messages or ()):
        if not isinstance(msg, dict) or msg.get('role') != 'assistant' or msg.get('phase') != 'final_answer':
            continue
        if (msg.get('tool_only') or msg.get('worktree_conflict_child') or msg.get('worktree_deploy_child')
                or msg.get('is_intermediate') is True):
            continue
        tm = msg.get('team_meta')
        if isinstance(tm, dict) and (tm.get('is_intermediate') is True
                                   or (tm.get('kind') and tm['kind'] != 'role_reply')):
            continue
        return msg
    return None


def _latest_turn_assistant_text(messages):
    """Collect the model's full explanation text from the current turn before asking a question."""
    parts = []
    for msg in reversed(messages or ()):
        if not isinstance(msg, dict):
            continue
        if msg.get('role') == 'user':
            break
        if msg.get('role') != 'assistant' or msg.get('tool_only'):
            continue
        text = str(msg.get('text') or '').strip()
        if not text:
            continue
        if not parts or parts[-1] != text:
            parts.append(text)
    if parts:
        parts.reverse()
        return '\n\n'.join(parts)
    fallback = _final_assistant_message(messages)
    return str((fallback or {}).get('text') or '').strip()


_UNREADABLE = object()  # a transcript read that failed, as opposed to a turn without a final answer
_UNSET = object()


def _team_public(sid, team_pub=_UNSET):
    if team_pub is _UNSET:
        try:
            team_pub = teams.public_session_info(sid, slim=True, copy_result=False)
        except Exception:
            team_pub = None
    return team_pub or {}


def _historical_activity(task, now):
    last_act = task.get('last_activity_at') or task.get('updated_at') or 0
    return isinstance(last_act, (int, float)) and 0 < last_act < now - 600


def _completion_key(task, final_msg):
    err = str(task.get('last_error') or '')
    if final_msg is not None:
        material = 'msg:%s\n%s\nerr:%s' % (final_msg.get('timestamp'), final_msg.get('text', ''), err)
    else:
        stamp = task.get('last_activity_at') or task.get('updated_at') or 0
        material = 'meta:%s:%s:%s:%s' % (task.get('turn_id') or '', stamp, task.get('last_event') or '', err)
    return hashlib.sha256(material.encode('utf-8')).hexdigest()


def _session_endpoint(board, sid, task):
    provider = task.get('provider') or 'codex'
    tpath_hint = (
        getattr(board, 'antigravity_transcripts', {}).get(sid) if provider == 'antigravity'
        else getattr(board, 'claude_transcripts', {}).get(sid) if provider == 'claude'
        else None
    )
    rpath_hint = getattr(board, 'rollout_paths', {}).get(sid) if provider == 'codex' else None
    try:
        info = resolve_session_origin(task, transcript_path=tpath_hint, rollout_path=rpath_hint)
        ep = info.get('endpoint')
        if ep:
            return ep
    except Exception:
        pass
    return task.get('endpoint') or ('claude_cli' if provider == 'claude' else 'codex_app')


def _is_bridge_with_questions(obj):
    return obj is not None and callable(getattr(obj, 'pending_questions', None)) and callable(getattr(obj, 'answer_question', None))


def _legacy_config_present():
    try:
        cfg_path = paths.DATA_DIR / 'feishu-config.json'
        if not cfg_path.is_file():
            return False
        data = json_load_safe(cfg_path)
        return bool(isinstance(data, dict) and data.get('profile') and data.get('chat_id'))
    except Exception:
        return False


def json_load_safe(path):
    import json
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def build_setup_steps(domain, *, credentials_set, token_ok, connection_state, recipient_set, test_clicked):
    console_url = DOMAINS.get(domain, DOMAINS['feishu'])['console']
    return [
        {
            'id': 'create_app',
            'step': 1,
            'title': '创建企业自建应用并开启机器人能力',
            'done': bool(credentials_set),
            'detail': '在开发者后台创建企业自建应用，并在「添加应用能力」中添加「机器人」。',
            'url': console_url,
        },
        {
            'id': 'permissions',
            'step': 2,
            'title': '开通发消息权限',
            'done': bool(credentials_set and recipient_set and test_clicked),
            'detail': '在「权限管理」开通 im:message:send_as_bot（或 im:message）。',
        },
        {
            'id': 'credentials',
            'step': 3,
            'title': '填写 App ID / App Secret 并验证凭据',
            'done': bool(credentials_set and token_ok),
            'detail': '复制「凭证与基础信息」中的 App ID 与 App Secret 填入塔台并验证令牌。',
        },
        {
            'id': 'long_connection',
            'step': 4,
            'title': '启用长连接并配置卡片回调',
            'done': connection_state == 'connected',
            'detail': '先启用塔台飞书通道使长连接显示「已连接」，再到飞书后台「事件与回调 → 回调配置」选「使用长连接接收回调」保存，并添加 card.action.trigger（新版）。',
        },
        {
            'id': 'publish',
            'step': 5,
            'title': '发布应用版本',
            'done': bool(test_clicked),
            'detail': '在「版本管理与发布」创建版本，确保可用范围包含你自己或目标群成员并提交发布。',
        },
        {
            'id': 'recipient',
            'step': 6,
            'title': '设置通知接收者与操作授权',
            'done': bool(recipient_set),
            'detail': '推荐使用 open_id（ou_ 开头），或先填邮箱发确认卡点击「确认是我」自动捕获；发往群聊时请填写允许点击审批/答题按钮的成员 open_id。',
        },
        {
            'id': 'test_card',
            'step': 7,
            'title': '发送测试卡片并验证按钮回传',
            'done': bool(test_clicked),
            'detail': '点击「发送测试卡片」，在飞书里点击卡片按钮，卡片原地变为已处理即完成接入。',
        },
    ]


class FeishuService:
    """Manages Feishu settings, long connection, outbound cards and two-way sync on a Board."""

    def __init__(self, board, *, runtime_options=None):
        self.board = board
        self._runtime_options = dict(runtime_options or {})
        self._lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._candidate_lock = threading.Lock()  # strict leaf lock; never acquire other locks inside

        self._settings = default_feishu_settings()
        self._settings_error = ''
        self._conn_key = None
        self._api = None
        self._channel = None
        self._longconn = None
        self._last_error = ''
        self._unavailable_reason = ''

        self._unsubscribe_approvals = None
        self._unsubscribe_sessions = None
        self._dirty_candidates = set()
        self._cold_reconciled = False
        self._worker = None
        self._scanner = None
        self._stop_event = threading.Event()
        self._scan_wakeup = threading.Event()
        self._running = False
        self._seeded = False

        # Runtime tracking (guarded by self._state_lock).
        self._state = self._load_state()
        self._inline_feishu_tickets = {}  # ticket_id -> event_id while Feishu callback decides
        self._questions = {}              # request_id -> record dict
        self._question_by_ticket = {}     # ticket_key -> request_id
        self._confirmations = {}          # request_id -> confirmation record dict
        self._confirmation_by_key = {}    # ckey -> request_id
        self._delivered_stage_notices = {}  # notice_key -> timestamp
        self._recent_board_answered = {}  # session_id -> timestamp
        self._test_cards = {}             # request_id -> test card record
        self._last_test_card = None
        self._completion_scan_fp = {}     # session_id -> lightweight skip fingerprint
        self._design_dismissal_cache = {}  # session_id -> (ledger stamp, dismissed)
        self._deploy_scan_snapshot = None

    # -- runtime option helpers ---------------------------------------------------------------

    def set_runtime_options(self, **options):
        with self._lock:
            self._runtime_options.update(options)

    def _secret_store(self):
        with self._lock:
            store = self._runtime_options.get('secret_store')
        if isinstance(store, SecretStore) or (store is not None and hasattr(store, 'get') and hasattr(store, 'set')):
            return store
        return default_secret_store(paths.DATA_DIR)

    def _clock(self):
        fn = self._runtime_options.get('clock')
        return fn() if callable(fn) else time.time()

    def _monotonic(self):
        fn = self._runtime_options.get('monotonic')
        return fn() if callable(fn) else time.monotonic()

    def _merge_seconds(self):
        val = self._runtime_options.get('merge_seconds')
        return float(val) if isinstance(val, (int, float)) and val > 0 else float(MERGE_SECONDS)

    def _has_active_or_pending_work(self):
        with self._state_lock:
            if self._state.get('active_sessions'):
                return True
            if any(r.get('state') == 'pending' for r in self._questions.values()):
                return True
            if any(r.get('state') == 'pending' for r in self._confirmations.values()):
                return True
        with self._candidate_lock:
            if self._dirty_candidates:
                return True
        active_ids_fn = getattr(self.board, 'active_session_ids', None)
        if callable(active_ids_fn):
            try:
                if active_ids_fn():
                    return True
            except Exception:
                pass
        return False

    def _scan_interval(self):
        with self._lock:
            val = self._runtime_options.get('scan_interval')
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
        return float(DEFAULT_SCAN_INTERVAL) if self._has_active_or_pending_work() else float(IDLE_SCAN_INTERVAL)

    def _has_custom_longconn(self):
        opts = self._runtime_options
        return bool(opts.get('longconn_factory') or opts.get('connector') or opts.get('connector_factory'))

    def _make_api(self, config, *, max_attempts=4):
        opts = self._runtime_options
        kwargs = {'max_attempts': max_attempts}
        if opts.get('transport') is not None:
            kwargs['transport'] = opts['transport']
        if callable(opts.get('monotonic')):
            kwargs['clock'] = opts['monotonic']
        if callable(opts.get('sleep')):
            kwargs['sleep'] = opts['sleep']
        if callable(opts.get('rng')):
            kwargs['rng'] = opts['rng']
        if opts.get('timeout') is not None:
            kwargs['timeout'] = float(opts['timeout'])
        return FeishuApiClient(config, **kwargs)

    def _make_longconn(self, config, *, on_card_action):
        opts = self._runtime_options
        custom_factory = opts.get('longconn_factory')
        if callable(custom_factory):
            return custom_factory(config=config, on_card_action=on_card_action, on_state=self._on_longconn_state)
        kwargs = {
            'on_card_action': on_card_action,
            'on_state': self._on_longconn_state,
        }
        connector = opts.get('connector')
        if connector is None and callable(opts.get('connector_factory')):
            connector = opts['connector_factory']()
        if connector is not None:
            kwargs['connector'] = connector
        if opts.get('transport') is not None:
            kwargs['transport'] = opts['transport']
        if callable(opts.get('monotonic')):
            kwargs['clock'] = opts['monotonic']
        if callable(opts.get('rng')):
            kwargs['rng'] = opts['rng']
        for opt_key in ('handler_deadline', 'reconnect_base', 'pong_grace', 'poll', 'timeout'):
            if opts.get(opt_key) is not None:
                kwargs[opt_key] = opts[opt_key]
        return LongConnectionClient(config, **kwargs)

    def _has_custom_shared_channel(self):
        return callable(self._runtime_options.get('shared_channel_factory'))

    def _shared_relay_params(self):
        from tatai.remote import settings as remote_settings
        opts = self._runtime_options
        allow_loopback = bool(opts.get('shared_allow_insecure_loopback'))
        override_url = str(opts.get('shared_relay_url') or '').strip()
        try:
            rcfg = remote_settings.load_remote_settings(paths.DATA_DIR, allow_insecure_loopback=allow_loopback)
        except Exception:
            rcfg = remote_settings.default_remote_settings()
        relay_url = override_url or str(rcfg.get('relay_url') or '').strip() or remote_settings.DEFAULT_RELAY_URL
        agent_name = str(rcfg.get('agent_name') or '').strip() or remote_settings.default_agent_name()
        return relay_url, agent_name, allow_loopback

    def _make_shared_channel(self, *, relay_url, identity, agent_name, board_url=''):
        opts = self._runtime_options
        factory = opts.get('shared_channel_factory')
        if callable(factory):
            return factory(
                relay_url=relay_url,
                identity=identity,
                agent_name=agent_name,
                on_card_action=self._on_raw_card_action,
                on_binding_change=self._on_shared_binding_change,
                on_state=self._on_longconn_state,
            )
        kwargs = {
            'relay_url': relay_url,
            'identity': identity,
            'agent_name': agent_name,
            'board_url': board_url,
            'on_card_action': self._on_raw_card_action,
            'on_binding_change': self._on_shared_binding_change,
            'on_state': self._on_longconn_state,
            'allow_insecure_loopback': bool(opts.get('shared_allow_insecure_loopback')),
            'ssl_context': opts.get('shared_ssl_context'),
        }
        if opts.get('reconnect_base') is not None:
            kwargs['reconnect_base'] = float(opts['reconnect_base'])
        return RelayFeishuChannel(**kwargs)

    def sync_remote_identity(self):
        """Push updated agent_name / board_url to RelayFeishuHub after remote settings change."""
        try:
            _, agent_name, _ = self._shared_relay_params()
            burl = board_home_url(self.board)
        except Exception:
            return False
        with self._lock:
            ch = self._longconn if isinstance(self._longconn, RelayFeishuChannel) else None
        if ch is None:
            return False
        return ch.sync_agent_meta(agent_name=agent_name, board_url=burl)

    def _ready_channel(self):
        """Return self._channel only when ready to deliver outbound messages (bound in shared mode)."""
        ch = self._channel
        if ch is None:
            return None
        if isinstance(ch, RelayFeishuChannel) and not ch.bound:
            return None
        return ch

    def _card_device_label(self):
        """Return short device identifier ONLY when multiple devices are bound, else ''."""
        with self._lock:
            ch = self._channel
            lc = self._longconn
        active_relay = ch if isinstance(ch, RelayFeishuChannel) else (lc if isinstance(lc, RelayFeishuChannel) else None)
        hub_count = getattr(active_relay, 'bound_device_count', None) if active_relay is not None else None
        multi = False
        if isinstance(hub_count, int):
            multi = hub_count > 1
        else:
            try:
                has_peers = getattr(self.board, 'has_configured_peers', None)
                multi = bool(callable(has_peers) and has_peers())
            except Exception:
                pass
        if not multi:
            return ''
        name = ''
        try:
            from tatai.remote import settings as remote_settings
            rcfg = remote_settings.load_remote_settings(paths.DATA_DIR)
            raw_name = str(rcfg.get('agent_name') or '').strip()
            if raw_name and raw_name != '我的电脑':
                name = raw_name
        except Exception:
            pass
        if not name and active_relay is not None and active_relay.agent_name and active_relay.agent_name != '我的电脑':
            name = active_relay.agent_name
        if not name:
            try:
                name = socket.gethostname().split('.')[0].strip()
            except OSError:
                name = ''
        return cards.clip(name or '本机', 18)

    # -- persistent direct_state (inside storage feishu_state table) --------------------------

    def _default_state(self):
        return {
            'version': 1,
            'started_at': self._clock(),
            'last_completion_keys': {},
            'deploy_notice_keys': {},
            'sent_confirmation_keys': {},
            'active_sessions': [],
            'completion_cards': {},
            'approvals': {},
            'detected_open_id': None,
            'detected_at': None,
            'last_token_ok_at': None,
        }

    def _load_state(self):
        base = self._default_state()
        try:
            all_state = storage.load_feishu_state(paths.DATA_DIR)
        except Exception:
            return base
        saved = all_state.get(STATE_NAMESPACE) if isinstance(all_state, dict) else None
        if not isinstance(saved, dict):
            return base
        merged = dict(base)
        for key in ('started_at', 'detected_open_id', 'detected_at', 'last_token_ok_at'):
            if key in saved:
                merged[key] = saved[key]
        if isinstance(saved.get('last_completion_keys'), dict):
            merged['last_completion_keys'] = dict(saved['last_completion_keys'])
        if isinstance(saved.get('deploy_notice_keys'), dict):
            merged['deploy_notice_keys'] = dict(saved['deploy_notice_keys'])
        if isinstance(saved.get('sent_confirmation_keys'), dict):
            merged['sent_confirmation_keys'] = dict(saved['sent_confirmation_keys'])
        if isinstance(saved.get('active_sessions'), list):
            merged['active_sessions'] = [s for s in saved['active_sessions'] if isinstance(s, str)]
        if isinstance(saved.get('completion_cards'), dict):
            cleaned_cards = {}
            pruned_sids = set()
            for c_sid, c_info in saved['completion_cards'].items():
                if isinstance(c_info, dict) and observed_sessions.is_ignored_background_session(
                    title=c_info.get('title'),
                ):
                    pruned_sids.add(c_sid)
                    continue
                cleaned_cards[c_sid] = c_info
            merged['completion_cards'] = cleaned_cards
            if pruned_sids:
                merged['active_sessions'] = [s for s in merged['active_sessions'] if s not in pruned_sids]
        if isinstance(saved.get('approvals'), dict):
            merged['approvals'] = dict(saved['approvals'])
        return merged

    def _save_state(self):
        with self._state_lock:
            # Prune bounded maps so state stays compact.
            comp_keys = self._state.setdefault('last_completion_keys', {})
            if len(comp_keys) > MAX_COMPLETION_KEYS:
                drop = list(comp_keys.keys())[:-MAX_COMPLETION_KEYS]
                for k in drop:
                    comp_keys.pop(k, None)
            comp_cards = self._state.setdefault('completion_cards', {})
            if len(comp_cards) > MAX_COMPLETION_CARDS:
                oldest = sorted(comp_cards.items(), key=lambda kv: kv[1].get('at', 0))[:-MAX_COMPLETION_CARDS]
                for k, _ in oldest:
                    comp_cards.pop(k, None)
            approvals = self._state.setdefault('approvals', {})
            if len(approvals) > MAX_APPROVAL_HISTORY:
                oldest = sorted(approvals.items(), key=lambda kv: kv[1].get('at', 0))[:-MAX_APPROVAL_HISTORY]
                for k, _ in oldest:
                    approvals.pop(k, None)
            sent_confirmations = self._state.setdefault('sent_confirmation_keys', {})
            if len(sent_confirmations) > MAX_COMPLETION_KEYS:
                drop = list(sent_confirmations.keys())[:-MAX_COMPLETION_KEYS]
                for k in drop:
                    sent_confirmations.pop(k, None)
            snapshot = {
                'version': 1,
                'started_at': self._state.get('started_at'),
                'last_completion_keys': dict(comp_keys),
                'deploy_notice_keys': dict(self._state.get('deploy_notice_keys') or {}),
                'sent_confirmation_keys': dict(sent_confirmations),
                'active_sessions': list(self._state.get('active_sessions') or [])[-200:],
                'completion_cards': dict(comp_cards),
                'approvals': dict(approvals),
                'detected_open_id': self._state.get('detected_open_id'),
                'detected_at': self._state.get('detected_at'),
                'last_token_ok_at': self._state.get('last_token_ok_at'),
            }
        try:
            all_state = storage.load_feishu_state(paths.DATA_DIR)
            if not isinstance(all_state, dict):
                all_state = {}
            all_state[STATE_NAMESPACE] = snapshot
            storage.save_feishu_state(paths.DATA_DIR, all_state)
        except Exception as exc:
            log.warning('feishu direct state persist failed: %s', scrub(exc, 160))

    # -- settings management ------------------------------------------------------------------

    def load_settings(self):
        """Read current settings from disk (does not mutate disk)."""
        return load_feishu_settings(paths.DATA_DIR)

    def _secret_is_set(self, app_id):
        if not app_id:
            return False
        try:
            return bool(self._secret_store().has(app_id))
        except Exception:
            return False

    def public_settings(self):
        """Sanitized settings payload for GET /api/feishu/settings (never exposes app_secret)."""
        settings = self.load_settings()
        return public_feishu_settings(settings, app_secret_set=self._secret_is_set(settings.get('app_id')))

    def direct_enabled(self):
        """True when new Feishu channel (shared or custom) is enabled (no keychain call)."""
        with self._lock:
            if self._running and self._settings.get('enabled'):
                mode = self._settings.get('mode') or ('custom' if self._settings.get('app_id') else 'shared')
                if mode == 'shared' or self._settings.get('app_id'):
                    return True
        try:
            cfg = load_feishu_settings(paths.DATA_DIR)
        except Exception:
            return False
        mode = cfg.get('mode') or ('custom' if cfg.get('app_id') else 'shared')
        return bool(cfg.get('enabled') and (mode == 'shared' or cfg.get('app_id')))

    def update_settings(self, payload):
        """Validate, persist settings & write-only secret, and hot-reload/reconnect the service."""
        if not isinstance(payload, dict):
            raise FeishuConfigError('settings', '飞书配置必须是 JSON 对象')
        unknown = sorted(set(payload.keys()) - UPDATE_KEYS)
        if unknown:
            raise FeishuConfigError(unknown[0], '包含不支持的飞书配置项：%s' % unknown[0])

        try:
            current = load_feishu_settings(paths.DATA_DIR)
        except (FeishuStorageError, FeishuConfigError):
            current = default_feishu_settings()

        clear_secret = payload.get('clear_app_secret', False)
        if not isinstance(clear_secret, bool):
            raise FeishuConfigError('clear_app_secret', 'clear_app_secret 必须是布尔值')

        adopt_detected = payload.get('adopt_detected_open_id', False)
        if not isinstance(adopt_detected, bool):
            raise FeishuConfigError('adopt_detected_open_id', 'adopt_detected_open_id 必须是布尔值')

        raw_secret = payload.get('app_secret', None)
        if raw_secret is not None and not isinstance(raw_secret, str):
            raise FeishuConfigError('app_secret', 'App Secret 必须是字符串')
        new_secret = raw_secret.strip() if isinstance(raw_secret, str) else ''
        if clear_secret and new_secret:
            raise FeishuConfigError('app_secret', '不能同时传入新的 App Secret 与 clear_app_secret=true')
        if new_secret:
            validate_app_secret(new_secret)

        persisted_patch = {k: v for k, v in payload.items() if k in PERSISTED_KEYS}
        if adopt_detected:
            with self._state_lock:
                detected = self._state.get('detected_open_id')
            if not detected or not _OPEN_ID_RE.match(str(detected)):
                raise FeishuConfigError('adopt_detected_open_id', '尚未捕获到有效的飞书 open_id，请先发送确认卡并点击按钮')
            persisted_patch['recipient'] = {'type': 'open_id', 'id': detected}
            existing_ops = list(persisted_patch.get('allowed_operators')
                                if 'allowed_operators' in persisted_patch
                                else (current.get('allowed_operators') or []))
            if detected not in existing_ops:
                existing_ops.append(detected)
            persisted_patch['allowed_operators'] = existing_ops

        # Pre-validate target app_id and secret availability before mutating disk/secret store.
        candidate_app_id = persisted_patch.get('app_id', current.get('app_id', ''))
        if isinstance(candidate_app_id, str):
            candidate_app_id = candidate_app_id.strip()

        if new_secret and not candidate_app_id:
            raise FeishuConfigError('app_id', '保存 App Secret 前请先填写 App ID')

        store = self._secret_store()
        if clear_secret:
            has_secret_after = False
        elif new_secret:
            has_secret_after = True
        else:
            has_secret_after = bool(candidate_app_id and store.has(candidate_app_id))

        normalized = validate_feishu_settings(persisted_patch, base=current, has_secret=has_secret_after)

        # Persist secret first (or clear it), then persist settings file atomically.
        if clear_secret:
            for aid in {normalized['app_id'], current.get('app_id') or ''}:
                if aid:
                    store.delete(aid)
        elif new_secret:
            store.set(normalized['app_id'], new_secret)

        saved = save_feishu_settings(normalized, paths.DATA_DIR, has_secret=has_secret_after)
        self._apply_settings(saved, force_reconnect=False)
        self.board.bump_event_seq()
        return public_feishu_settings(saved, app_secret_set=has_secret_after)

    # -- lifecycle ----------------------------------------------------------------------------

    def start(self):
        """Start according to ``feishu-settings.json`` (no network/threads when disabled)."""
        try:
            settings = load_feishu_settings(paths.DATA_DIR)
        except (FeishuStorageError, FeishuConfigError) as exc:
            with self._lock:
                self._settings = default_feishu_settings()
                self._settings_error = scrub(exc, 240)
                self._last_error = self._settings_error
            return False
        with self._lock:
            self._settings_error = ''
        return self._apply_settings(settings, force_reconnect=False)

    def _subscribe_observers_locked(self):
        """Subscribe to approval and session mutation streams while holding self._lock."""
        if self._unsubscribe_approvals is None and getattr(self.board, 'approvals', None) is not None:
            self._unsubscribe_approvals = self.board.approvals.subscribe(self._on_approval_event)
        if self._unsubscribe_sessions is None:
            add_obs = getattr(self.board, 'add_session_observer', None)
            if callable(add_obs):
                self._unsubscribe_sessions = add_obs(self._on_session_mutated)

    def _on_session_mutated(self, sid, event_kind=None):
        """Record a mutated session ID and wake the background scanner in O(1)."""
        if event_kind in _DISPLAY_ONLY_SESSION_EVENTS:
            return
        if sid:
            with self._candidate_lock:
                self._dirty_candidates.add(sid)
        self._scan_wakeup.set()

    def stop(self):
        """Stop long connection, scanner, approval subscription and background sync worker."""
        with self._lock:
            longconn = self._longconn
            self._longconn = None
            self._channel = None
            self._api = None
            self._conn_key = None
            unsub = self._unsubscribe_approvals
            self._unsubscribe_approvals = None
            unsub_sessions = self._unsubscribe_sessions
            self._unsubscribe_sessions = None
            worker = self._worker
            self._worker = None
            scanner = self._scanner
            self._scanner = None
            self._running = False
            self._seeded = False
            self._cold_reconciled = False
            self._stop_event.set()
            self._scan_wakeup.set()
        with self._candidate_lock:
            self._dirty_candidates.clear()
        if unsub is not None:
            try:
                unsub()
            except Exception:
                pass
        if unsub_sessions is not None:
            try:
                unsub_sessions()
            except Exception:
                pass
        if longconn is not None:
            try:
                longconn.stop()
            except Exception:
                pass
        if scanner is not None and scanner is not threading.current_thread():
            scanner.join(timeout=2.0)
        if worker is not None:
            try:
                worker.shutdown(wait=False)
            except Exception:
                pass

    def reconnect(self):
        """Force re-establishment of the Feishu long connection."""
        settings = self.load_settings()
        if not settings.get('enabled'):
            raise FeishuConfigError('enabled', '飞书通知未启用')
        mode = settings.get('mode') or ('custom' if settings.get('app_id') else 'shared')
        if mode == 'custom':
            if not settings.get('app_id') or not self._secret_is_set(settings['app_id']):
                raise FeishuConfigError('app_secret', '飞书凭据未配置完整')
            if not self._has_custom_longconn() and not websockets_available():
                raise FeishuUnavailable()
        else:
            if not self._has_custom_shared_channel() and not websockets_available():
                raise FeishuUnavailable()
        self._apply_settings(settings, force_reconnect=True)
        self.board.bump_event_seq()
        return self.status()

    def ensure_connected(self):
        """Ensure long connection is running when saved settings are enabled."""
        try:
            settings = self.load_settings()
        except Exception:
            return False
        if not settings.get('enabled'):
            return False
        with self._lock:
            lc = self._longconn
            lc_state = lc.state if lc is not None else 'idle'
            if self._running and lc is not None and lc_state in ('connected', 'connecting', 'reconnecting'):
                return True
        return self._apply_settings(settings, force_reconnect=True)

    def _apply_settings(self, settings, *, force_reconnect=False):
        if not settings.get('enabled'):
            with self._lock:
                self._settings = dict(settings)
                self._settings_error = ''
                self._last_error = ''
                self._unavailable_reason = ''
            self.stop()
            return False

        mode = settings.get('mode') or ('custom' if settings.get('app_id') else 'shared')
        if mode == 'shared':
            return self._apply_shared_settings(settings, force_reconnect=force_reconnect)

        app_id = settings.get('app_id') or ''
        secret = self._secret_store().get(app_id) if app_id else None
        if not app_id or not secret:
            with self._lock:
                self._settings = dict(settings)
                self._last_error = '飞书凭据不完整，请填写 App ID 和 App Secret'
            self.stop()
            return False

        try:
            base_cfg = build_feishu_config(settings, secret, need_recipient=False)
            full_cfg = build_feishu_config(settings, secret, need_recipient=True) if settings.get('recipient') else None
        except FeishuConfigError as exc:
            with self._lock:
                self._settings = dict(settings)
                self._last_error = scrub(exc, 240)
            self.stop()
            return False

        conn_key = (
            'custom',
            settings['domain'],
            settings['open_base'],
            settings['accounts_base'],
            settings['token_api'],
            app_id,
            hashlib.sha256(secret.encode('utf-8')).hexdigest(),
        )

        old_longconn = None
        need_new_conn = False
        with self._lock:
            self._settings = dict(settings)
            self._settings_error = ''
            self._last_error = ''
            self._unavailable_reason = ''
            same_conn = (not force_reconnect and self._conn_key == conn_key and self._api is not None)
            if same_conn:
                api = self._api
                if full_cfg is not None:
                    ch = FeishuChannel(full_cfg, api=api)
                    ch.longconn = self._longconn
                    self._channel = ch
                else:
                    self._channel = None
                if self._longconn is None or self._longconn.state in ('stopped', 'failed'):
                    old_longconn = self._longconn
                    self._longconn = None
                    need_new_conn = True
            else:
                old_longconn = self._longconn
                self._longconn = None
                api = self._make_api(base_cfg)
                self._api = api
                self._conn_key = conn_key
                self._channel = FeishuChannel(full_cfg, api=api) if full_cfg is not None else None
                need_new_conn = True

            if self._worker is None:
                self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='feishu-sync')
            self._subscribe_observers_locked()
            self._stop_event.clear()
            self._running = True
            should_seed = not self._seeded

        if old_longconn is not None:
            try:
                old_longconn.stop()
            except Exception:
                pass

        if need_new_conn:
            if self._has_custom_longconn() or websockets_available():
                try:
                    new_lc = self._make_longconn(base_cfg, on_card_action=self._on_raw_card_action)
                    new_lc.start()
                    with self._lock:
                        if self._running:
                            self._longconn = new_lc
                            if self._channel is not None:
                                self._channel.longconn = new_lc
                        else:
                            new_lc.stop()
                except FeishuUnavailable as exc:
                    with self._lock:
                        self._unavailable_reason = scrub(exc, 240)
                except Exception as exc:
                    with self._lock:
                        self._last_error = scrub(exc, 240)
            else:
                with self._lock:
                    self._unavailable_reason = FeishuUnavailable().args[0]

        if should_seed:
            self.seed_existing()
            self._submit_work(self._reconcile_persisted_approvals)

        # Start scanner thread if not alive.
        with self._lock:
            if self._running and (self._scanner is None or not self._scanner.is_alive()):
                self._scanner = threading.Thread(target=self._scan_loop, name='feishu-scanner', daemon=True)
                self._scanner.start()

        # Yield legacy lark-cli bridge if active.
        stop_legacy = getattr(self.board, 'stop_legacy_feishu', None)
        if callable(stop_legacy):
            try:
                stop_legacy()
            except Exception:
                pass

        return True

    def _apply_shared_settings(self, settings, *, force_reconnect=False):
        from tatai.remote.identity_store import IdentityStore
        try:
            relay_url, agent_name, _ = self._shared_relay_params()
            identity = IdentityStore(paths.DATA_DIR).load_or_create()
        except Exception as exc:
            with self._lock:
                self._settings = dict(settings)
                self._last_error = scrub(exc, 240)
            self.stop()
            return False

        conn_key = ('shared', relay_url, identity.public_raw)
        old_longconn = None
        need_new_conn = False
        with self._lock:
            merged_settings = dict(settings)
            self._settings_error = ''
            self._last_error = ''
            self._unavailable_reason = ''
            same_conn = (
                not force_reconnect
                and self._conn_key == conn_key
                and isinstance(self._longconn, RelayFeishuChannel)
                and self._longconn.state not in ('stopped', 'failed')
            )
            if same_conn:
                self._longconn.sync_agent_meta(agent_name=agent_name, board_url=board_home_url(self.board))
                if self._longconn.bound and self._longconn.open_id:
                    merged_settings['recipient'] = {'type': 'open_id', 'id': self._longconn.open_id}
                self._channel = self._longconn
                self._api = None
            else:
                old_longconn = self._longconn
                self._longconn = None
                self._channel = None
                self._api = None
                self._conn_key = conn_key
                need_new_conn = True
            self._settings = merged_settings

            if self._worker is None:
                self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='feishu-sync')
            self._subscribe_observers_locked()
            self._stop_event.clear()
            self._running = True
            should_seed = not self._seeded

        if old_longconn is not None:
            try:
                old_longconn.stop()
            except Exception:
                pass

        if need_new_conn:
            if self._has_custom_shared_channel() or websockets_available():
                try:
                    new_ch = self._make_shared_channel(
                        relay_url=relay_url,
                        identity=identity,
                        agent_name=agent_name,
                        board_url=board_home_url(self.board),
                    )
                    new_ch.start()
                    with self._lock:
                        if self._running:
                            self._longconn = new_ch
                            self._channel = new_ch
                        else:
                            new_ch.stop()
                except FeishuUnavailable as exc:
                    with self._lock:
                        self._unavailable_reason = scrub(exc, 240)
                except Exception as exc:
                    with self._lock:
                        self._last_error = scrub(exc, 240)
            else:
                with self._lock:
                    self._unavailable_reason = FeishuUnavailable().args[0]

        if should_seed:
            self.seed_existing()
            self._submit_work(self._reconcile_persisted_approvals)

        with self._lock:
            if self._running and (self._scanner is None or not self._scanner.is_alive()):
                self._scanner = threading.Thread(target=self._scan_loop, name='feishu-scanner', daemon=True)
                self._scanner.start()

        stop_legacy = getattr(self.board, 'stop_legacy_feishu', None)
        if callable(stop_legacy):
            try:
                stop_legacy()
            except Exception:
                pass
        return True

    def _on_shared_binding_change(self, info):
        if not isinstance(info, dict):
            return
        bound = bool(info.get('bound'))
        open_id = str(info.get('open_id') or '').strip()
        target_rec = {'type': 'open_id', 'id': open_id} if (bound and _OPEN_ID_RE.match(open_id)) else None

        changed_in_mem = False
        with self._lock:
            mode = self._settings.get('mode') or ('custom' if self._settings.get('app_id') else 'shared')
            if mode == 'shared' and self._settings.get('recipient') != target_rec:
                self._settings['recipient'] = target_rec
                changed_in_mem = True

        if changed_in_mem:
            try:
                disk_cfg = load_feishu_settings(paths.DATA_DIR)
                disk_mode = disk_cfg.get('mode') or ('custom' if disk_cfg.get('app_id') else 'shared')
                if disk_mode == 'shared' and disk_cfg.get('recipient') != target_rec:
                    disk_cfg['recipient'] = target_rec
                    save_feishu_settings(disk_cfg, paths.DATA_DIR)
            except Exception as exc:
                log.debug('shared feishu recipient sync skipped: %s', scrub(exc, 120))
            if target_rec is not None:
                self._scan_wakeup.set()

        try:
            self.board.bump_event_seq()
        except Exception:
            pass

    def _on_longconn_state(self, state, error):
        with self._lock:
            if error:
                self._last_error = scrub(error, 200)
            elif state == 'connected':
                self._last_error = ''
        try:
            self.board.bump_event_seq()
        except Exception:
            pass

    # -- status & summary ---------------------------------------------------------------------

    def status(self):
        """Detailed status snapshot for GET /api/feishu/status (local-only)."""
        try:
            settings = self.load_settings()
            storage_err = ''
        except (FeishuStorageError, FeishuConfigError) as exc:
            settings = default_feishu_settings()
            storage_err = scrub(exc, 240)

        mode = settings.get('mode') if settings.get('mode') in MODES else ('custom' if settings.get('app_id') else 'shared')
        app_id = settings.get('app_id') or ''
        app_secret_set = self._secret_is_set(app_id)
        recipient = settings.get('recipient')
        recipient_set = isinstance(recipient, dict) and bool(recipient.get('type') and recipient.get('id'))
        ws_ok = websockets_available()
        has_custom_lc = self._has_custom_longconn() or self._has_custom_shared_channel()

        with self._lock:
            lc = self._longconn
            lc_snap = lc.status() if lc is not None else None
            last_error = storage_err or self._settings_error or self._last_error
            unavail = self._unavailable_reason

        if lc_snap is not None:
            conn_state = lc_snap.get('state') or 'idle'
            if lc_snap.get('last_error'):
                last_error = scrub(lc_snap['last_error'], 200)
            conn_id = lc_snap.get('conn_id') or ''
            connected_at = lc_snap.get('connected_at')
            connections = int(lc_snap.get('connections') or 0)
        else:
            conn_state = 'idle'
            conn_id = ''
            connected_at = None
            connections = 0

        enabled = bool(settings.get('enabled'))
        shared_bound = False
        shared_open_id = ''
        shared_bot_name = 'Tower'
        shared_bot_state = 'idle'
        shared_device_count = None
        pending_bind_code = None
        bind_code_expires_at = None

        if mode == 'shared':
            if isinstance(lc_snap, dict) and 'bound' in lc_snap:
                shared_bound = bool(lc_snap.get('bound'))
                shared_open_id = str(lc_snap.get('open_id') or '') if shared_bound else ''
                shared_bot_name = str(lc_snap.get('bot_name') or 'Tower')
                shared_bot_state = str(lc_snap.get('bot_longconn_state') or 'idle')
                shared_device_count = lc_snap.get('bound_device_count')
                pending_bind_code = lc_snap.get('pending_code')
                bind_code_expires_at = lc_snap.get('code_expires_at')
            elif recipient_set and recipient.get('type') == 'open_id':
                shared_bound = True
                shared_open_id = recipient['id']

            credentials_set = True
            recipient_set = shared_bound
            if shared_bound and shared_open_id:
                recipient = {'type': 'open_id', 'id': shared_open_id}
            configured = shared_bound
            available = bool(enabled and configured and not storage_err)
            actions = bool(enabled and (ws_ok or has_custom_lc) and conn_state != 'failed')
            reason = ''
            if storage_err:
                reason = storage_err
            elif not enabled:
                reason = '飞书通知尚未启用（点击生成绑定码即可一键开启）'
            elif not ws_ok and not has_custom_lc:
                reason = unavail or FeishuUnavailable().args[0]
            elif conn_state == 'failed':
                reason = '飞书共享通道连接失败：' + (last_error or '未知错误')
            elif not shared_bound:
                reason = '已连接官方 Tower 机器人，请生成 6 位绑定码发送给飞书机器人完成绑定'
        else:
            credentials_set = bool(app_id and app_secret_set)
            configured = bool(credentials_set and recipient_set)
            available = bool(enabled and configured and not storage_err)
            actions = bool(enabled and credentials_set and (ws_ok or has_custom_lc) and conn_state != 'failed')
            reason = ''
            if storage_err:
                reason = storage_err
            elif not enabled:
                reason = '飞书通知尚未启用'
            elif not credentials_set:
                reason = '尚未填写完整的 App ID 和 App Secret'
            elif not ws_ok and not has_custom_lc:
                reason = unavail or FeishuUnavailable().args[0]
            elif conn_state == 'failed':
                reason = '卡片按钮长连接已停止：' + (last_error or '未知错误')
            elif not recipient_set:
                reason = '长连接已就绪，请设置通知接收者以开启卡片推送'

        with self._state_lock:
            detected_open_id = self._state.get('detected_open_id')
            detected_at = self._state.get('detected_at')
            last_token_ok_at = self._state.get('last_token_ok_at')
            last_test = dict(self._last_test_card) if isinstance(self._last_test_card, dict) else None

        domain = settings.get('domain') or 'feishu'
        legacy_present = _legacy_config_present()
        steps = build_setup_steps(
            domain,
            credentials_set=credentials_set,
            token_ok=bool(last_token_ok_at or conn_state == 'connected'),
            connection_state=conn_state,
            recipient_set=recipient_set,
            test_clicked=bool(last_test and last_test.get('clicked')),
        )

        return {
            'enabled': enabled,
            'mode': mode,
            'configured': configured,
            'credentials_set': credentials_set,
            'recipient_set': recipient_set,
            'available': available,
            'actions': actions,
            'websockets_available': ws_ok,
            'connection_state': conn_state,
            'last_error': scrub(last_error, 200) if last_error else '',
            'reason': scrub(reason, 240) if reason else '',
            'conn_id': conn_id,
            'connected_at': connected_at,
            'connections': connections,
            'domain': domain,
            'console_url': DOMAINS.get(domain, DOMAINS['feishu'])['console'],
            'recipient': ({'type': recipient['type'], 'id': recipient['id']} if recipient_set and isinstance(recipient, dict) else None),
            'detected_open_id': detected_open_id,
            'detected_at': detected_at,
            'last_test_card': last_test,
            'shared_bound': shared_bound,
            'shared_open_id': shared_open_id,
            'shared_bot_name': shared_bot_name,
            'shared_bot_state': shared_bot_state,
            'shared_device_count': shared_device_count,
            'pending_bind_code': pending_bind_code,
            'bind_code_expires_at': bind_code_expires_at,
            'legacy_bridge_detected': legacy_present,
            'legacy_bridge_active': bool(legacy_present and not (enabled and (mode == 'shared' or app_id))),
            'setup_steps': steps,
        }

    def summary(self):
        """Lightweight in-memory summary for GET /api/summary (no I/O, no keychain, no lazy import)."""
        with self._lock:
            settings = self._settings
            enabled = bool(settings.get('enabled'))
            mode = settings.get('mode') or ('custom' if settings.get('app_id') else 'shared')
            app_id = bool(settings.get('app_id'))
            rec = settings.get('recipient')
            ready_ch = self._ready_channel()
            if mode == 'shared':
                configured = bool(enabled and ready_ch is not None)
            else:
                configured = bool(enabled and app_id and self._api is not None and isinstance(rec, dict))
            lc = self._longconn
            lc_state = lc.state if lc is not None else ('idle' if enabled else 'disabled')
            last_err = self._settings_error or self._last_error
            if lc is not None and lc.last_error:
                last_err = lc.last_error
            if self._settings_error:
                state = 'error'
            elif not enabled:
                state = 'disabled'
            else:
                state = lc_state
            available = bool(enabled and ready_ch is not None and not self._settings_error)
            actions = bool(enabled and lc is not None and lc_state != 'failed' and not self._unavailable_reason)
        return {
            'enabled': enabled,
            'mode': mode,
            'configured': configured,
            'state': state,
            'available': available,
            'actions': actions,
            'last_error': scrub(last_err, 160) if last_err else '',
        }

    # -- test-token & test-card ---------------------------------------------------------------

    def test_token(self, overrides=None):
        """Verify App ID / App Secret via ``tenant_token(force=True)``; starts longconn if enabled."""
        overrides = dict(overrides or {})
        try:
            saved = load_feishu_settings(paths.DATA_DIR)
        except (FeishuStorageError, FeishuConfigError):
            saved = default_feishu_settings()

        domain = overrides.get('domain') if overrides.get('domain') is not None else saved.get('domain', 'feishu')
        open_base = overrides.get('open_base') if overrides.get('open_base') is not None else saved.get('open_base', '')
        accounts_base = (overrides.get('accounts_base') if overrides.get('accounts_base') is not None
                         else saved.get('accounts_base', ''))
        token_api = overrides.get('token_api') if overrides.get('token_api') is not None else saved.get('token_api', 'internal')
        app_id = overrides.get('app_id') if overrides.get('app_id') is not None else saved.get('app_id', '')
        if not isinstance(app_id, str):
            raise FeishuConfigError('app_id', 'app_id 必须是字符串')
        app_id = app_id.strip()

        raw_secret = overrides.get('app_secret')
        if raw_secret is not None and not isinstance(raw_secret, str):
            raise FeishuConfigError('app_secret', 'App Secret 必须是字符串')
        secret = raw_secret.strip() if isinstance(raw_secret, str) else ''
        if not secret and app_id and app_id == saved.get('app_id'):
            secret = self._secret_store().get(app_id) or ''

        probe_settings = validate_feishu_settings({
            'enabled': False,
            'domain': domain,
            'open_base': open_base,
            'accounts_base': accounts_base,
            'token_api': token_api,
            'app_id': app_id,
            'recipient': None,
        })
        cfg = build_feishu_config(probe_settings, secret, need_recipient=False)
        api = self._make_api(cfg, max_attempts=2)
        api.tenant_token(force=True)
        expires_in = api.token_expires_in()

        with self._state_lock:
            self._state['last_token_ok_at'] = self._clock()
        self._save_state()

        if saved.get('enabled') and saved.get('app_id'):
            self.ensure_connected()

        self.board.bump_event_seq()
        return {
            'ok': True,
            'expires_in': int(round(expires_in)) if expires_in is not None else 0,
            'status': self.status(),
        }

    def _ensure_shared_active_channel(self):
        """Ensure shared mode is enabled and return the active RelayFeishuChannel."""
        try:
            saved = load_feishu_settings(paths.DATA_DIR)
        except (FeishuStorageError, FeishuConfigError):
            saved = default_feishu_settings()
        saved_mode = saved.get('mode') or ('custom' if saved.get('app_id') else 'shared')
        if not saved.get('enabled') or saved_mode != 'shared':
            self.update_settings({'enabled': True, 'mode': 'shared'})
        else:
            self.ensure_connected()
        with self._lock:
            ch = self._longconn
            unavail = self._unavailable_reason
            last_err = self._last_error
        if not isinstance(ch, RelayFeishuChannel):
            if unavail:
                raise FeishuUnavailable()
            raise FeishuConfigError('mode', last_err or '无法启动官方 Tower 飞书通道')
        return ch

    def request_shared_bind_code(self):
        """Request a 6-digit binding code from the official Tower Feishu gateway."""
        ch = self._ensure_shared_active_channel()
        _, agent_name, _ = self._shared_relay_params()
        res = ch.request_bind_code(agent_name=agent_name)
        self.board.bump_event_seq()
        return {
            'ok': True,
            'code': res['code'],
            'expires_at': res['expires_at'],
            'bot_name': res['bot_name'],
            'status': self.status(),
        }

    def bind_shared_target(self, payload=None):
        """Send a one-click binding confirmation card via email or open_id using the shared Tower bot."""
        payload = dict(payload or {})
        raw_rec = payload.get('recipient') if isinstance(payload.get('recipient'), dict) else payload
        rec = normalize_recipient(raw_rec)
        if not rec or rec['type'] not in ('email', 'open_id'):
            raise FeishuConfigError('recipient', '请填写有效的飞书邮箱（email）或个人 open_id（ou_ 开头）')
        ch = self._ensure_shared_active_channel()
        _, agent_name, _ = self._shared_relay_params()
        res = ch.bind_by_identifier(rec['type'], rec['id'], agent_name=agent_name)
        self.board.bump_event_seq()
        return {
            'ok': True,
            'message_id': res.get('message_id'),
            'recipient': dict(rec),
            'status': self.status(),
        }

    def unbind_shared(self):
        """Unbind this desktop from its Feishu open_id on the shared Tower gateway."""
        with self._lock:
            ch = self._longconn if isinstance(self._longconn, RelayFeishuChannel) else None
        if ch is not None:
            try:
                ch.unbind()
            except Exception as exc:
                log.warning('shared feishu remote unbind warning: %s', scrub(exc, 160))
        try:
            saved = load_feishu_settings(paths.DATA_DIR)
            saved_mode = saved.get('mode') or ('custom' if saved.get('app_id') else 'shared')
            if saved_mode == 'shared' and saved.get('recipient') is not None:
                saved['recipient'] = None
                save_feishu_settings(saved, paths.DATA_DIR)
        except Exception:
            pass
        with self._lock:
            if (self._settings.get('mode') or 'shared') == 'shared':
                self._settings['recipient'] = None
        self.board.bump_event_seq()
        return {'ok': True, 'status': self.status()}

    def send_schedule_notice(self, job, run, *, auto_paused=False, quiet_silent=False, target_url=None) -> str:
        """Send a schedule result without allowing notification failures to stop the scheduler."""
        if run.get('notify_status') in ('suppressed_handoff', 'suppressed_acked'):
            return run['notify_status']
        if quiet_silent:
            return 'suppressed_quiet'
        try:
            policy = job.get('notify_policy', 'always')
            status = run.get('status')
            paused = bool(auto_paused) or status in ('auto_paused', 'callback_dead_letter')
            error_result = status in ('failed', 'missed', 'callback_dead_letter') or run.get('watch_trigger') == 'expired'
            if policy == 'never':
                return 'skipped'
            if not paused:
                if job.get('job_kind') == 'async_watch' and status == 'succeeded' and not run.get('watch_trigger'):
                    return 'skipped'
                if policy == 'on_error' and not error_result:
                    return 'skipped'
                if policy == 'on_trigger' and not (error_result or status == 'triggered'
                                                   or run.get('triggered_condition')):
                    return 'skipped'
                if policy == 'always' and status == 'skipped':
                    return 'skipped'
                if policy not in ('always', 'on_error', 'on_trigger'):
                    return 'skipped'
            with self._lock:
                channel = self._ready_channel() if self._settings.get('enabled') else None
            if channel is None:
                return 'disabled'
            sid = run.get('target_session_id')
            if job.get('job_kind') == 'async_watch':
                sid = sid or job.get('created_by_session_id')
            data = {key: run.get(key) for key in ('status', 'scheduled_for', 'trigger_source',
                    'duration_ms', 'exit_code', 'summary', 'error', 'stdout_tail', 'stderr_tail', 'watch_trigger')}
            data.update(job_id=job.get('job_id'), job_name=job.get('name'),
                        job_kind=job.get('job_kind'), watch_meta=job.get('watch_meta'),
                        target_kind=job.get('target_kind'), next_run_at=job.get('next_run_at'),
                        timezone=job.get('timezone'),
                        session_id=sid, auto_paused=paused,
                        url=target_url if target_url is not None else
                        session_url(self.board, sid) if sid else board_home_url(self.board, allow_loopback=True))
            channel.deliver(Notice('schedule', data), idempotency_key=('watch-dead-letter:%s' % run['callback_event_id']
                                                         if run.get('callback_event_id') else 'sched:%s' % run['run_id']))
            return 'sent'
        except Exception as exc:
            reason = re.sub(r'(?i)(access_token|app_secret|refresh_token)([\"\']?\s*[:=]\s*[\"\']?)[^\s\"\',}]+',
                            r'\1\2***', scrub(exc, 200))
            log.warning('schedule notice failed: %s', reason)
            return 'failed'

    def send_test_card(self, overrides=None):
        """Send an interactive test (or email ``确认是我`` bind) card."""
        overrides = dict(overrides or {})
        saved = load_feishu_settings(paths.DATA_DIR)
        saved_mode = saved.get('mode') or ('custom' if saved.get('app_id') else 'shared')
        if saved_mode == 'shared' and not overrides.get('app_id'):
            if 'recipient' in overrides and isinstance(overrides['recipient'], dict):
                ch_now = self._longconn
                if not (isinstance(ch_now, RelayFeishuChannel) and ch_now.bound):
                    return self.bind_shared_target({'recipient': overrides['recipient']})
            ch = self._ensure_shared_active_channel()
            if not ch.bound:
                ch._connected_event.wait(timeout=3.0)
            if not ch.bound or not ch.open_id:
                raise FeishuConfigError('recipient', '请先通过 6 位绑定码或飞书邮箱完成绑定后再发送测试卡片')
            rec = {'type': 'open_id', 'id': ch.open_id}
            request_id = 'test_' + secrets.token_hex(8)
            card_data = {
                'request_id': request_id,
                'title': 'Tower 飞书连接测试',
                'host': 'Tower',
                'project': '连接测试',
                'question': '这是 Tower 发送的交互测试卡片。点击下方按钮验证双向回传（不会执行任何本机操作）。',
                'options': [{'id': 'confirm_ok', 'label': '确认收到'}],
                'state': 'pending',
            }
            delivery = ch.deliver(Notice('question', card_data), idempotency_key=request_id)
            now = self._clock()
            record = {
                'request_id': request_id,
                'message_id': delivery.message_id,
                'mode': 'test',
                'auto_bind': False,
                'recipient': dict(rec),
                'card_data': card_data,
                'created_at': now,
                'clicked': False,
                'operator': '',
                'clicked_at': None,
            }
            with self._state_lock:
                self._test_cards[request_id] = record
                self._last_test_card = {
                    'request_id': request_id,
                    'message_id': delivery.message_id,
                    'mode': 'test',
                    'clicked': False,
                    'operator': '',
                    'clicked_at': None,
                }
            self.board.bump_event_seq()
            return {
                'ok': True,
                'request_id': request_id,
                'message_id': delivery.message_id,
                'mode': 'test',
                'recipient': dict(rec),
                'status': self.status(),
            }

        app_id = saved.get('app_id') or ''
        secret = self._secret_store().get(app_id) if app_id else ''

        merged = dict(saved)
        if 'recipient' in overrides:
            merged['recipient'] = overrides['recipient']
        merged = validate_feishu_settings(merged)
        cfg = build_feishu_config(merged, secret, need_recipient=True)

        rec = merged['recipient']
        mode = 'bind' if (overrides.get('mode') == 'bind' or rec['type'] == 'email') else 'test'
        auto_bind = bool(overrides.get('auto_bind', False))
        request_id = 'test_' + secrets.token_hex(8)
        if mode == 'bind':
            card_data = {
                'request_id': request_id,
                'title': '塔台飞书绑定确认',
                'host': '塔台',
                'project': '连接测试',
                'question': '如果你收到了这张卡片，请点击下方「确认是我」完成身份绑定。塔台会记录你的飞书 open_id 并验证长连接回调。',
                'options': [{'id': 'confirm_me', 'label': '确认是我'}],
                'state': 'pending',
            }
        else:
            card_data = {
                'request_id': request_id,
                'title': '塔台飞书连接测试',
                'host': '塔台',
                'project': '连接测试',
                'question': '这是塔台发送的交互测试卡片。点击下方按钮验证长连接回调（不会执行任何本机操作）。',
                'options': [{'id': 'confirm_ok', 'label': '确认收到'}],
                'state': 'pending',
            }

        with self._lock:
            api = self._api if (self._api is not None and self._api.config.app_id == cfg.app_id
                                and self._api.config.open_url == cfg.open_url) else None
        if api is None:
            api = self._make_api(cfg, max_attempts=2)
        channel = FeishuChannel(cfg, api=api)
        delivery = channel.deliver(Notice('question', card_data), idempotency_key=request_id)

        now = self._clock()
        record = {
            'request_id': request_id,
            'message_id': delivery.message_id,
            'mode': mode,
            'auto_bind': auto_bind,
            'recipient': dict(rec),
            'card_data': card_data,
            'created_at': now,
            'clicked': False,
            'operator': '',
            'clicked_at': None,
        }
        with self._state_lock:
            self._test_cards[request_id] = record
            if len(self._test_cards) > MAX_TEST_CARDS:
                oldest = sorted(self._test_cards.items(), key=lambda kv: kv[1]['created_at'])[:-MAX_TEST_CARDS]
                for k, _ in oldest:
                    self._test_cards.pop(k, None)
            self._last_test_card = {
                'request_id': request_id,
                'message_id': delivery.message_id,
                'mode': mode,
                'clicked': False,
                'operator': '',
                'clicked_at': None,
            }

        if saved.get('enabled'):
            self.ensure_connected()

        self.board.bump_event_seq()
        return {
            'ok': True,
            'request_id': request_id,
            'message_id': delivery.message_id,
            'mode': mode,
            'recipient': dict(rec),
            'status': self.status(),
        }

    # -- approval ticket two-way sync ---------------------------------------------------------

    def _submit_work(self, fn, *args, **kwargs):
        with self._lock:
            worker = self._worker
            running = self._running
        if not running or worker is None:
            return
        try:
            worker.submit(fn, *args, **kwargs)
        except RuntimeError:
            pass

    def _on_approval_event(self, event):
        if not isinstance(event, dict):
            return
        ev_type = event.get('type')
        ticket = event.get('ticket')
        if not isinstance(ticket, dict) or not ticket.get('id') or approval_model.is_business_ticket(ticket):
            return
        if ticket.get('channel') == 'external':
            return
        if ev_type == approval_store.EVENT_CREATED:
            self._submit_work(self._sync_approval_created, dict(ticket))
        elif ev_type == approval_store.EVENT_UPDATED:
            tid = ticket['id']
            decided_via = (ticket.get('decided_by') or {}).get('via') if isinstance(ticket.get('decided_by'), dict) else None
            with self._state_lock:
                inline = tid in self._inline_feishu_tickets and decided_via == 'feishu'
            if inline:
                # The Feishu callback response is updating this card inline; avoid a racing PATCH.
                with self._state_lock:
                    entry = self._state.setdefault('approvals', {}).get(tid)
                    if isinstance(entry, dict):
                        entry['state'] = ticket.get('state')
                self._save_state()
                return
            self._submit_work(self._sync_approval_updated, dict(ticket))

    def _session_display_title(self, sid, task=None, fallback=''):
        custom = None
        if sid:
            try:
                from tatai.web.handlers.sessions import load_custom_titles
                titles = load_custom_titles(self.board)
                if isinstance(titles, dict):
                    custom = titles.get(sid)
            except Exception:
                titles = getattr(self.board, 'custom_titles', None)
                if isinstance(titles, dict):
                    custom = titles.get(sid)
        task_dict = task if isinstance(task, dict) else {}
        return custom or task_dict.get('custom_title') or task_dict.get('title') or fallback

    def _ticket_context(self, ticket):
        sid = ticket.get('session_id') or ''
        with self.board.lock:
            task = dict(self.board.sessions.get(sid) or {}) if sid else {}
        endpoint = ticket.get('endpoint')
        if not endpoint or endpoint == 'unknown':
            endpoint = _session_endpoint(self.board, sid, task) if task else ''
        detail = ticket.get('detail') if isinstance(ticket.get('detail'), dict) else {}
        cwd = detail.get('cwd') or task.get('cwd') or ''
        project_name = task.get('project_name') or ''
        session_title = self._session_display_title(sid, task)
        model = task.get('model') or ''
        host = _host_label(task.get('provider'), endpoint=endpoint)
        url = session_url(self.board, sid) if sid else ''
        device = self._card_device_label()
        return {
            'session_id': sid,
            'endpoint': endpoint,
            'cwd': cwd,
            'project_name': project_name,
            'session_title': session_title,
            'model': model,
            'host': host,
            'device': device,
            'url': url,
        }

    def _sync_approval_created(self, ticket):
        if approval_model.is_business_ticket(ticket):
            return
        with self._lock:
            channel = self._ready_channel()
            settings = dict(self._settings)
        if channel is None:
            return
        sid = ticket.get('session_id') or ''
        if sid:
            with self.board.lock:
                excluded = sid in getattr(self.board, 'excluded_sessions', ())
                t_row = self.board.sessions.get(sid)
            if excluded or (isinstance(t_row, dict) and observed_sessions.is_ignored_background_session(t_row)):
                return
        ctx = self._ticket_context(ticket)
        if not should_notify(
            settings,
            category='approval',
            endpoint=ctx['endpoint'],
            project_name=ctx['project_name'],
            cwd=ctx['cwd'],
        ):
            return
        tid = ticket['id']
        notice = Notice('approval', {
            'ticket': ticket,
            'url': ctx['url'],
            'host': ctx['host'],
            'device': ctx['device'],
            'project': ctx['project_name'],
            'session_title': ctx['session_title'],
            'model': ctx['model'],
        })
        try:
            delivery = channel.deliver(notice, idempotency_key='apr:' + tid)
        except Exception as exc:
            log.warning('feishu approval card deliver failed for %s: %s', tid, scrub(exc, 160))
            return
        with self._state_lock:
            self._state.setdefault('approvals', {})[tid] = {
                'message_id': delivery.message_id,
                'session_id': ctx['session_id'],
                'url': ctx['url'],
                'host': ctx['host'],
                'device': ctx['device'],
                'project': ctx['project_name'],
                'session_title': ctx['session_title'],
                'model': ctx['model'],
                'state': ticket.get('state') or 'pending',
                'at': self._clock(),
            }
        self._save_state()

    def _sync_approval_updated(self, ticket):
        if approval_model.is_business_ticket(ticket):
            return
        tid = ticket['id']
        with self._state_lock:
            entry = dict(self._state.setdefault('approvals', {}).get(tid) or {})
        message_id = entry.get('message_id')
        if not message_id:
            return
        with self._lock:
            channel = self._ready_channel()
        if channel is None:
            return
        sid = ticket.get('session_id') or entry.get('session_id') or ''
        url = session_url(self.board, sid) if sid else entry.get('url') or ''
        host = entry.get('host') or _host_label(endpoint=ticket.get('endpoint'))
        notice = Notice('approval', {
            'ticket': ticket,
            'url': url,
            'host': host,
            'device': entry.get('device') or self._card_device_label(),
            'project': entry.get('project') or '',
            'session_title': entry.get('session_title') or '',
            'model': entry.get('model') or '',
        })
        try:
            channel.update(Delivery('feishu', message_id), notice)
        except Exception as exc:
            log.warning('feishu approval card update failed for %s: %s', tid, scrub(exc, 160))
            return
        with self._state_lock:
            stored = self._state.setdefault('approvals', {}).get(tid)
            if isinstance(stored, dict):
                stored['state'] = ticket.get('state') or stored.get('state')
        self._save_state()

    # -- incoming Feishu card callback handling -----------------------------------------------

    def _on_raw_card_action(self, event):
        action = action_from_event(event)
        if action is None:
            return None
        try:
            reply = self.on_action(action)
        except Exception as exc:
            log.warning('feishu action handler failed: %s', scrub(exc, 200))
            return callback_response(ActionReply('处理失败，请到看板查看', 'error'))
        return callback_response(reply if isinstance(reply, ActionReply) else None)

    def on_action(self, action):
        """Handle a card button click (``Action``) and return an ``ActionReply`` quickly (<2.5 s)."""
        if action.kind == 'question':
            with self._state_lock:
                is_test = action.ref_id in self._test_cards
            if is_test:
                return self._handle_test_card_action(action)
            return self._handle_question_action(action)
        if action.kind == 'approval':
            return self._handle_approval_action(action)
        if action.kind == 'confirmation':
            return self._handle_confirmation_action(action)
        return ActionReply('暂不支持此操作', 'warning')

    def _handle_test_card_action(self, action):
        now = self._clock()
        with self._state_lock:
            entry = self._test_cards.get(action.ref_id)
            if entry is None:
                return ActionReply('测试卡片已过期', 'warning')
            if now - entry.get('created_at', 0) > TEST_CARD_TTL:
                return ActionReply('测试卡片已过期，请重新发送', 'warning')
            operator = str(action.operator or '').strip()
            valid_open_id = bool(_OPEN_ID_RE.match(operator))
            entry['clicked'] = True
            entry['clicked_at'] = now
            if valid_open_id:
                entry['operator'] = operator
                self._state['detected_open_id'] = operator
                self._state['detected_at'] = now
            if isinstance(self._last_test_card, dict) and self._last_test_card.get('request_id') == action.ref_id:
                self._last_test_card['clicked'] = True
                self._last_test_card['clicked_at'] = now
                if valid_open_id:
                    self._last_test_card['operator'] = operator
            mode = entry['mode']
            auto_bind = bool(entry.get('auto_bind'))
            chosen_label = '确认是我' if mode == 'bind' else '确认收到'
            updated_data = dict(entry['card_data'], state='answered', answer=chosen_label, answered_via='feishu')
            entry['card_data'] = updated_data

        self._save_state()
        if auto_bind and valid_open_id:
            try:
                self.update_settings({'adopt_detected_open_id': True})
            except Exception as exc:
                log.warning('feishu auto_bind failed: %s', scrub(exc, 160))
        else:
            self.board.bump_event_seq()

        toast = ('已确认身份，已记录你的 open_id' if (mode == 'bind' and valid_open_id)
                 else '测试成功，长连接回传正常')
        return ActionReply(toast, 'success', Notice('question', updated_data))

    def _handle_approval_action(self, action):
        store = getattr(self.board, 'approvals', None)
        ticket = store.get(action.ref_id) if store is not None else None
        if approval_model.is_business_ticket(ticket):
            return ActionReply('请在看板处理业务授权', 'error')
        with self._lock:
            settings = dict(self._settings)
        allowed, reason = is_operator_allowed(settings, action.operator)
        if not allowed:
            return ActionReply(reason or '无权操作此审批卡片', 'error')

        store = getattr(self.board, 'approvals', None)
        if store is None:
            return ActionReply('审批服务未就绪', 'error')

        tid = action.ref_id
        started = self._monotonic()
        with self._state_lock:
            self._inline_feishu_tickets[tid] = action.event_id or secrets.token_hex(4)
        try:
            result = store.decide(
                tid,
                action.choice,
                decided_by={'via': 'feishu', 'device_id': action.operator or 'feishu'},
            )
        finally:
            with self._state_lock:
                self._inline_feishu_tickets.pop(tid, None)

        ticket = result.ticket if isinstance(result.ticket, dict) else None
        notice = None
        if ticket is not None:
            ctx = self._ticket_context(ticket)
            notice = Notice('approval', {
                'ticket': ticket,
                'url': ctx['url'],
                'host': ctx['host'],
                'device': ctx['device'],
                'project': ctx['project_name'],
                'session_title': ctx['session_title'],
                'model': ctx['model'],
            })

        if result.ok:
            deadline = float(self._runtime_options.get('handler_deadline') or 2.5)
            if ticket is not None and (self._monotonic() - started) >= max(deadline - 0.1, 0.1):
                # Callback response may have already hit the late reply deadline; fall back to PATCH.
                self._submit_work(self._sync_approval_updated, dict(ticket))
            done_text = cards.DECISION_DONE.get(action.choice, '已处理')
            return ActionReply(done_text, 'success', notice)

        if result.code == approval_store.FORBIDDEN:
            return ActionReply('受远程权限上限限制，请在电脑端批准', 'error')
        if result.code == approval_store.ALREADY_DECIDED:
            return ActionReply('该审批已在别处处理', 'warning', notice)
        if result.code == approval_store.EXPIRED_CODE:
            return ActionReply('该审批已过期', 'warning', notice)
        if result.code == approval_store.CLOSED:
            return ActionReply('该审批已失效或已被撤回', 'warning', notice)
        if result.code == approval_store.NOT_FOUND:
            return ActionReply('审批票据不存在或看板已重启', 'warning')
        return ActionReply('该操作当前不可用，请到看板处理', 'error')

    def _submit_question_answers(self, record, answers_map):
        """Deliver resolved question answers to Claude, Antigravity, Codex CLI bridge, or Codex App IPC."""
        provider = record['provider']
        source = record.get('source') or provider
        sid = record['session_id']
        ticket_id = record['ticket_id']
        from tatai.core import hook_bridge
        questions = record.get('q_specs') or (record.get('card_data') or {}).get('questions') or []
        group = {'id': ticket_id, 'turn_id': record.get('turn_id'), 'questions': [
            {**q, 'id': q.get('qid') or q.get('id') or f'q{i}',
             'question': q.get('orig_question') or q.get('question') or ''}
            for i, q in enumerate(questions) if isinstance(q, dict)
        ]}
        resolved = False
        if provider in ('claude', 'antigravity'):
            waits = claude_waits(self.board) if provider == 'claude' else antigravity_waits(self.board)
            with self.board.lock:
                ticket = next((t for t in waits.pending(sid, 'question') if t['id'] == ticket_id), None)
                with waits.lock:
                    live = waits.tickets.get(ticket_id) if ticket else None
                    if live is None or live.get('result') is not None or live.get('resolving'):
                        return False
                    live['resolving'] = True
            try:
                host_group = (claude_queue.question_group(ticket) if provider == 'claude'
                              else antigravity_queue.question_group(ticket))
                cleaned = {q['id']: answers_map[q['question']] for q in host_group['questions']
                           if q['question'] in answers_map}
                # Multi-select display titles may carry a suffix; use the original ticket text.
                for i, q in enumerate(ticket['detail'].get('questions') or []):
                    if q.get('question') in answers_map:
                        cleaned[f'q{i}'] = answers_map[q['question']]
                hook_bridge.notify_question_answered(
                    self.board, sid, host_group, cleaned, provider=provider,
                    delivery_channel='live_ticket', source='feishu',
                )
                with self.board.lock:
                    resolved = waits.resolve(sid, 'question', ticket_id, answers_map)
            finally:
                with self.board.lock, waits.lock:
                    if waits.tickets.get(ticket_id) is live:
                        live.pop('resolving', None)
            if resolved:
                with self.board.lock:
                    _clear_settled_followup(self.board, sid)
        elif source == 'codex_app':
            qsvc = getattr(self.board, 'questions', None)
            if qsvc is not None and callable(getattr(qsvc, 'answer', None)):
                try:
                    res = qsvc.answer(sid, {
                        'question_id': ticket_id,
                        'turn_id': record.get('turn_id') or '',
                        'answers': answers_map,
                        'client_request_id': 'feishu_' + secrets.token_hex(8),
                    })
                    resolved = bool(isinstance(res, dict) and res.get('ok'))
                    if resolved:
                        hook_bridge.notify_question_answered(
                            self.board, sid, group, answers_map, provider='codex',
                            delivery_channel='codex_app_native', source='feishu',
                        )
                        with self.board.lock:
                            _clear_settled_followup(self.board, sid)
                except Exception:
                    resolved = False
        elif provider == 'codex':
            with self.board.lock:
                fstate = self.board.followups.get(sid)
                bridge = fstate.get('bridge') if isinstance(fstate, dict) else None
            if _is_bridge_with_questions(bridge):
                try:
                    from tatai.core import hook_bridge
                    hook_bridge.answer_codex_bridge_question(
                        self.board, sid, bridge, {'question_id': ticket_id, 'answers': answers_map}, source='feishu',
                    )
                    resolved = True
                    with self.board.lock:
                        _clear_settled_followup(self.board, sid)
                except (BridgeError, ValueError):
                    resolved = False
        if resolved:
            try:
                from tatai.core import teams as _teams
                _teams.record_user_question_confirmation(
                    sid,
                    answers_map,
                    questions=record.get('q_specs') or (record.get('card_data') or {}).get('questions'),
                    source='feishu',
                    provider=source,
                    ticket_id=ticket_id,
                )
            except Exception:
                pass
        return resolved

    def _handle_question_action(self, action):
        with self._lock:
            settings = dict(self._settings)
        allowed, reason = is_operator_allowed(settings, action.operator)
        if not allowed:
            return ActionReply(reason or '无权回答此问题卡片', 'error')

        with self._state_lock:
            record = self._questions.get(action.ref_id)
            if record is None:
                return ActionReply('该问题卡片已过期或看板已重启', 'warning')
            if record['state'] != 'pending':
                return ActionReply('该问题已处理', 'warning', Notice('question', dict(record['card_data'])))

            # Multi-question / multi-select interactive selection & confirmation flow.
            if record.get('interactive_multi'):
                q_specs = record.get('q_specs') or []
                if action.choice == 'submit':
                    selected_map = record.setdefault('selected', {})
                    answers_map = {}
                    summary_parts = []
                    for qi, spec in enumerate(q_specs[:cards.MAX_QUESTIONS]):
                        chosen_ids = list(selected_map.get(str(qi)) or [])
                        labels = [spec['options_map'][oid] for oid in chosen_ids if oid in spec['options_map']]
                        if not labels:
                            return ActionReply('请先完成第 %d 题的选择' % (qi + 1), 'warning')
                        joined = '、'.join(labels)
                        key = spec['orig_question'] if record['provider'] in ('claude', 'antigravity') else spec['qid']
                        answers_map[key] = joined
                        summary_parts.append(joined)
                    answer_summary = '；'.join(summary_parts)
                else:
                    match = _MULTI_CHOICE_RE.match(action.choice)
                    if not match:
                        return ActionReply('无效选项，请到看板处理', 'error')
                    qi = int(match.group(1))
                    oid = match.group(2)
                    if qi < 0 or qi >= len(q_specs) or oid not in q_specs[qi]['options_map']:
                        return ActionReply('无效选项，请到看板处理', 'error')
                    spec = q_specs[qi]
                    label = spec['options_map'][oid]
                    selected_map = record.setdefault('selected', {})
                    cur = list(selected_map.get(str(qi)) or [])
                    if spec.get('multi'):
                        if oid in cur:
                            cur.remove(oid)
                            toast_prefix = '已取消：'
                        else:
                            cur.append(oid)
                            toast_prefix = '已勾选：'
                    else:
                        cur = [oid]
                        toast_prefix = '已选择：'
                    selected_map[str(qi)] = cur
                    updated_data = dict(
                        record['card_data'],
                        selected={k: list(v) for k, v in selected_map.items()},
                    )
                    record['card_data'] = updated_data
                    all_ready = all(bool(selected_map.get(str(i))) for i in range(min(len(q_specs), cards.MAX_QUESTIONS)))
                    hint = '，请点「确认提交」' if all_ready else ''
                    return ActionReply(toast_prefix + cards.clip(label, 24) + hint, 'info', Notice('question', updated_data))
            else:
                chosen_label = record['options_map'].get(action.choice)
                if not chosen_label:
                    return ActionReply('无效选项，请到看板处理', 'error')
                key = record['original_question'] if record['provider'] in ('claude', 'antigravity') else record['question_id']
                answers_map = {key: chosen_label}
                answer_summary = chosen_label

        resolved = self._submit_question_answers(record, answers_map)
        if resolved:
            with self._state_lock:
                record['state'] = 'answered'
                record['card_data'] = dict(
                    record['card_data'],
                    state='answered',
                    answer=answer_summary,
                    answered_via='feishu',
                )
                updated_data = dict(record['card_data'])
            self.board.bump_event_seq()
            return ActionReply('已回答：' + cards.clip(answer_summary, 30), 'success', Notice('question', updated_data))

        # Already answered on board / expired / cancelled.
        final_state, final_answer, final_via = self._infer_question_resolution(record)
        with self._state_lock:
            record['state'] = final_state
            record['card_data'] = dict(
                record['card_data'],
                state=final_state,
                answer=final_answer,
                answered_via=final_via,
            )
            updated_data = dict(record['card_data'])
        return ActionReply('该问题已在别处处理或已过期', 'warning', Notice('question', updated_data))

    def _handle_confirmation_action(self, action):
        with self._lock:
            settings = dict(self._settings)
        allowed, reason = is_operator_allowed(settings, action.operator)
        if not allowed:
            return ActionReply(reason or '无权操作此确认卡片', 'error')

        with self._state_lock:
            record = self._confirmations.get(action.ref_id)
            if record is None:
                return ActionReply('该确认卡片已过期或看板已重启', 'warning')
            if record['state'] != 'pending':
                return ActionReply('该确认请求已处理', 'warning', Notice('confirmation', dict(record['card_data'])))
            sid = record['session_id']
            mode = record['mode']
            expected_cp_id = record.get('checkpoint_id')

        if mode == 'checkpoint' and action.choice == 'resume_checkpoint':
            try:
                from tatai.core import team_orchestrator
                resume_fn = team_orchestrator.start_team_turn
                resume_kwargs = {'prompt': '', 'resume_checkpoint': True}
                if expected_cp_id is not None:
                    try:
                        sig = inspect.signature(resume_fn)
                        if 'expected_checkpoint_id' in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        ):
                            resume_kwargs['expected_checkpoint_id'] = expected_cp_id
                    except (TypeError, ValueError):
                        pass
                resume_fn(self.board, sid, **resume_kwargs)
                ok = True
                err_msg = ''
            except Exception as exc:
                ok = False
                err_msg = scrub(exc, 120)
            if ok:
                with self._state_lock:
                    record['state'] = 'confirmed'
                    record['card_data'] = dict(record['card_data'], state='confirmed', decided_via='feishu')
                    updated_data = dict(record['card_data'])
                return ActionReply('已确认继续执行下一阶段', 'success', Notice('confirmation', updated_data))
            return ActionReply(err_msg or '阶段检查点已变化，请到看板处理', 'warning')

        if mode == 'restatement' and action.choice in ('confirm', 'cancel'):
            from tatai.core.dispatch import resolve_session_confirmation
            status_code, body = resolve_session_confirmation(self.board, sid, action.choice)
            if status_code in (200, 202):
                new_state = 'confirmed' if action.choice == 'confirm' else 'cancelled'
                with self._state_lock:
                    record['state'] = new_state
                    record['card_data'] = dict(record['card_data'], state=new_state, decided_via='feishu')
                    updated_data = dict(record['card_data'])
                toast = '已确认并开始执行' if action.choice == 'confirm' else '已取消本次需求'
                return ActionReply(toast, 'success', Notice('confirmation', updated_data))
            with self._state_lock:
                record['state'] = 'expired'
                record['card_data'] = dict(record['card_data'], state='expired')
                updated_data = dict(record['card_data'])
            return ActionReply(cards.clip((body or {}).get('error') or '该需求已在别处处理', 50),
                               'warning', Notice('confirmation', updated_data))

        return ActionReply('不支持的确认操作', 'error')

    # -- session scanner: seed, completions, errors, pending questions ------------------------

    def trigger_scan(self, session_id=None):
        """Wake the background scanner immediately (non-blocking)."""
        if session_id:
            with self._candidate_lock:
                self._dirty_candidates.add(session_id)
        self._scan_wakeup.set()

    def notify_question_answered(self, session_id):
        """Called when a question is answered via the board UI so the Feishu card syncs immediately."""
        with self._state_lock:
            self._recent_board_answered[session_id] = self._clock()
        self.trigger_scan(session_id=session_id)

    def _filter_visible_task(self, sid, task, *, child_ids, excluded_ids, hidden_team_workers, rollout_paths):
        if (
            not isinstance(task, dict)
            or sid in child_ids
            or sid in excluded_ids
            or sid in hidden_team_workers
            or task.get('is_team_worker')
        ):
            return None
        if observed_sessions.is_ignored_background_session(task):
            return None
        provider = task.get('provider') or 'codex'
        visible = (
            task.get('observed_by_board')
            or task.get('created_by_board')
            or provider == 'trae'
            or sid in rollout_paths
        )
        return dict(task) if visible else None

    def _visible_sessions(self):
        try:
            child_ids = cli_continuations.all_child_ids()
        except Exception:
            child_ids = set()
        try:
            from tatai.core import teams
            hidden_team_workers = teams.all_hidden_worker_session_ids()
        except Exception:
            hidden_team_workers = set()
        with self.board.lock:
            rollout_paths = getattr(self.board, 'rollout_paths', {})
            excluded_ids = getattr(self.board, 'excluded_sessions', ())
            items = []
            for sid, task in list(getattr(self.board, 'sessions', {}).items()):
                visible = self._filter_visible_task(
                    sid,
                    task,
                    child_ids=child_ids,
                    excluded_ids=excluded_ids,
                    hidden_team_workers=hidden_team_workers,
                    rollout_paths=rollout_paths,
                )
                if visible is not None:
                    items.append(visible)
        return items

    def _load_visible_tasks(self, candidate_sids):
        sids = [sid for sid in (candidate_sids or ()) if sid]
        if not sids:
            return []
        try:
            child_ids = cli_continuations.all_child_ids()
        except Exception:
            child_ids = set()
        try:
            hidden_team_workers = teams.all_hidden_worker_session_ids(candidates=sids)
        except Exception:
            hidden_team_workers = set()
        with self.board.lock:
            sessions = getattr(self.board, 'sessions', {})
            rollout_paths = getattr(self.board, 'rollout_paths', {})
            excluded_ids = getattr(self.board, 'excluded_sessions', ())
            items = []
            for sid in sids:
                visible = self._filter_visible_task(
                    sid,
                    sessions.get(sid),
                    child_ids=child_ids,
                    excluded_ids=excluded_ids,
                    hidden_team_workers=hidden_team_workers,
                    rollout_paths=rollout_paths,
                )
                if visible is not None:
                    items.append(visible)
        return items

    def _read_final_message(self, sid):
        """The latest final answer, None when the turn has none, or _UNREADABLE when reading failed."""
        try:
            transcript = read_transcript(self.board, sid)
            return _final_assistant_message(transcript.get('messages') or [])
        except Exception:
            return _UNREADABLE

    def _read_question_context(self, sid):
        try:
            transcript = read_transcript(self.board, sid)
            raw = _latest_turn_assistant_text(transcript.get('messages') or [])
            return _card_summary(raw, 2400) if raw else ''
        except Exception:
            return ''

    def seed_existing(self):
        """Record existing completed sessions on first enable so historical turns are never re-sent."""
        sessions = self._visible_sessions()
        try:
            self._deployment_scan_records()
        except (OSError, sqlite3.Error) as exc:
            log.warning('feishu deployment notice seed failed: %s', scrub(exc, 140))
        now = self._clock()
        preexisting_ckeys = []
        for task in sessions:
            sid = task['session_id']
            with self.board.lock:
                fstate = dict(self.board.followups.get(sid) or {})
            if task.get('status') == 'completed' and fstate.get('status') == 'completed' and fstate.get('confirmation_pending'):
                req_tag = str(fstate.get('client_request_id') or task.get('turn_id') or int(fstate.get('updated_at') or 0))
                preexisting_ckeys.append('confirm:%s:%s' % (sid, req_tag))
            tpub = _team_public(sid, _UNSET)
            cp = tpub.get('checkpoint')
            if teams.checkpoint_requires_human(cp):
                cp_dict = cp if isinstance(cp, dict) else {}
                cp_id = cp_dict.get('checkpoint_id')
                cp_tag = str(cp_id or cp_dict.get('id') or tpub.get('round') or tpub.get('updated_at') or 'cp')
                preexisting_ckeys.append('checkpoint:%s:%s' % (sid, cp_tag))
        changed = False
        with self._state_lock:
            if not self._state.get('started_at'):
                self._state['started_at'] = now
            started_at = self._state['started_at']
            recent_cutoff = max(started_at, now) - 600
            active = set(self._state.get('active_sessions') or [])
            keys = self._state.setdefault('last_completion_keys', {})
            sent_confirmations = self._state.setdefault('sent_confirmation_keys', {})
            for ckey in preexisting_ckeys:
                if ckey not in sent_confirmations:
                    sent_confirmations[ckey] = now
                    changed = True
            for task in sessions:
                sid = task['session_id']
                if task.get('status') == 'running':
                    if sid not in active:
                        active.add(sid)
                        changed = True
                elif task.get('status') == 'completed':
                    last_act = task.get('last_activity_at') or task.get('updated_at') or task.get('created_at') or 0
                    if not isinstance(last_act, (int, float)) or last_act < recent_cutoff or sid in keys:
                        continue
                    final_msg = self._read_final_message(sid)
                    if final_msg is _UNREADABLE:
                        continue
                    key = _completion_key(task, final_msg)
                    if keys.get(sid) != key:
                        keys[sid] = key
                        changed = True
            self._state['active_sessions'] = list(active)
            self._seeded = True
            self._cold_reconciled = True
        if changed:
            self._save_state()

    def _reconcile_persisted_approvals(self):
        """Sync any previously sent pending approval cards whose tickets settled during a restart."""
        store = getattr(self.board, 'approvals', None)
        if store is None:
            return
        with self._state_lock:
            pending_ids = [
                tid for tid, entry in (self._state.get('approvals') or {}).items()
                if isinstance(entry, dict) and entry.get('state') == 'pending' and entry.get('message_id')
            ]
        for tid in pending_ids:
            ticket = store.get(tid)
            if isinstance(ticket, dict) and ticket.get('state') != 'pending':
                self._sync_approval_updated(ticket)

    def _scan_loop(self):
        while not self._stop_event.is_set():
            self._scan_wakeup.clear()
            try:
                self.scan_once(blocking=False)
            except Exception as exc:
                log.warning('feishu scanner pass failed: %s', scrub(exc, 160))
            finished = self._monotonic()
            if self._scan_wakeup.wait(self._scan_interval()):
                interval = self._runtime_options.get('event_coalesce_interval')
                if not isinstance(interval, (int, float)) or not 0 <= interval <= threading.TIMEOUT_MAX:
                    interval = DEFAULT_EVENT_COALESCE_INTERVAL
                remaining = interval - (self._monotonic() - finished)
                if remaining > 0 and self._stop_event.wait(remaining):
                    break

    def _collect_event_driven_candidates(self, dirty_sids, *, active_team_ids=None):
        """Collect O(active + pending + dirty) candidate session ID sets without O(N) board iteration."""
        q_sids = set()
        k_sids = set()
        c_sids = set(dirty_sids)

        try:
            q_sids.update(claude_waits(self.board).pending_session_ids('question'))
        except Exception:
            pass
        try:
            q_sids.update(antigravity_waits(self.board).pending_session_ids('question'))
        except Exception:
            pass

        with self.board.lock:
            followups = getattr(self.board, 'followups', None) or {}
            for sid, f in followups.items():
                if not isinstance(f, dict):
                    continue
                if _is_bridge_with_questions(f.get('bridge')) or f.get('question_pending'):
                    q_sids.add(sid)
                if f.get('confirmation_pending'):
                    k_sids.add(sid)

        active_ids_fn = getattr(self.board, 'active_session_ids', None)
        if callable(active_ids_fn):
            try:
                q_sids.update(active_ids_fn(provider='codex'))
            except Exception:
                pass
            try:
                c_sids.update(active_ids_fn())
            except Exception:
                pass

        with self._state_lock:
            pending_q_sids = {
                r['session_id'] for r in self._questions.values()
                if r.get('state') == 'pending' and r.get('session_id')
            }
            pending_c_sids = {
                r['session_id'] for r in self._confirmations.values()
                if r.get('state') == 'pending' and r.get('session_id')
            }
            active_state_sids = set(self._state.get('active_sessions') or ())

        q_sids.update(pending_q_sids)
        k_sids.update(pending_c_sids)
        c_sids.update(active_state_sids)

        if active_team_ids is None:
            active_team_ids = teams.active_team_session_ids()
        q_sids.update(active_team_ids)
        k_sids.update(active_team_ids)
        c_sids.update(active_team_ids)

        return q_sids, k_sids, c_sids, pending_q_sids, pending_c_sids

    def _deployment_scan_records(self):
        from tatai.web.handlers.worktree import completion_notification_records, worktree_store

        store = worktree_store(self.board)
        revision = (store.data_dir, store.write_revision())
        cached = self._deploy_scan_snapshot
        if cached is not None and revision == cached[0]:
            return cached[1], cached[2]
        records = completion_notification_records(self.board, records=store.list_worktrees())
        keys = {}
        for sid, record in records.items():
            if key := _deploy_notice_key(sid, record['meta'].get('deploy_terminal_notice')):
                keys[sid] = key
        if store.write_revision() == revision[1]:
            self._deploy_scan_snapshot = (revision, records, keys)
        return records, keys

    def scan_once(self, *, blocking=True):
        """One synchronous scan pass for completions/errors and pending questions."""
        if not self._scan_lock.acquire(blocking=blocking):
            return
        state_dirty = False

        def save_bookkeeping():
            nonlocal state_dirty
            state_dirty = True

        try:
            with self._lock:
                if not self._running or not self._settings.get('enabled'):
                    return
                channel = self._ready_channel()
                settings = dict(self._settings)
                has_observer = self._unsubscribe_sessions is not None
            if channel is None:
                return

            try:
                deploy_records, deploy_keys = self._deployment_scan_records()
            except (OSError, sqlite3.Error) as exc:
                log.warning('feishu deployment notice read failed: %s', scrub(exc, 140))
                deploy_records, deploy_keys = {}, {}
            with self._state_lock:
                cold_reconciled = self._cold_reconciled
                sent_notice_keys = self._state.get('deploy_notice_keys') or {}
                deploy_sids = {sid for sid, key in deploy_keys.items() if key not in sent_notice_keys}
                active_rows = self._state['active_sessions']
                active_sids = set(active_rows)
                known_completions = self._state['last_completion_keys'].keys() | active_sids
                scan_active = (active_rows, active_sids)

            active_q_keys = set()
            active_c_keys = set()

            event_driven = has_observer and cold_reconciled
            if event_driven:
                with self._candidate_lock:
                    dirty_sids = set(self._dirty_candidates)
                    self._dirty_candidates.clear()
                try:
                    active_team_ids = teams.active_team_session_ids()
                except Exception:
                    active_team_ids = frozenset()
                q_sids, k_sids, c_sids, pending_q_sids, pending_c_sids = self._collect_event_driven_candidates(
                    dirty_sids, active_team_ids=active_team_ids,
                )
                union_sids = q_sids | k_sids | c_sids | deploy_sids
                if not union_sids and not pending_q_sids and not pending_c_sids:
                    return
                sessions = self._load_visible_tasks(union_sids)
                flag_sids = {task['session_id'] for task in sessions} | pending_c_sids
            else:
                if has_observer:
                    with self._candidate_lock:
                        self._dirty_candidates.clear()
                sessions = self._visible_sessions()
                flag_sids = None

            try:
                team_flags = teams.runtime_flags(candidates=flag_sids)
            except Exception:
                team_flags = None
            all_summaries = getattr(teams, 'all_team_summaries', None)
            team_summaries = all_summaries() if callable(all_summaries) else {}
            try:
                active_watch_armed = schedule_store.active_watch_armed_times()
            except Exception:
                active_watch_armed = {}
            team_stamp_meta = None
            team_ledger_stamps = None
            team_completion_ids = None if team_flags is None else team_flags[0] | team_flags[1]
            now = self._clock()
            if any(
                task.get('status') == 'completed' and (not event_driven or task['session_id'] in c_sids)
                and (team_completion_ids is None or task['session_id'] in team_completion_ids)
                and (task['session_id'] in known_completions or not _historical_activity(task, now))
                for task in sessions
            ):
                try:
                    team_stamp_meta = teams.all_session_stamp_meta()
                except (OSError, sqlite3.Error):
                    pass
                try:
                    team_ledger_stamps = teams.all_ledger_stamps()
                except (OSError, sqlite3.Error):
                    pass
            team_public_by_sid = {}

            def summary_for(sid):
                if sid not in team_public_by_sid:
                    entry = team_summaries.get(sid)
                    if team_flags is not None and sid not in team_flags[0]:
                        team_public_by_sid[sid] = None
                    else:
                        team_public_by_sid[sid] = _team_public(sid, entry['public'] if entry is not None else _UNSET)
                return team_public_by_sid[sid]

            for task in sessions:
                sid = task['session_id']
                team_pub = summary_for(sid)
                if not event_driven or sid in q_sids:
                    try:
                        self._scan_task_questions(task, settings, channel, active_q_keys, team_pub=team_pub)
                    except Exception as exc:
                        log.warning('feishu question scan failed for %s: %s', sid, scrub(exc, 140))
                if not event_driven or sid in k_sids:
                    try:
                        self._scan_task_confirmations(task, settings, channel, active_c_keys, team_pub=team_pub)
                    except Exception as exc:
                        log.warning('feishu confirmation scan failed for %s: %s', sid, scrub(exc, 140))
                    try:
                        self._scan_task_stage_notices(task, settings, channel, team_pub=team_pub)
                    except Exception as exc:
                        log.warning('feishu stage notice scan failed for %s: %s', sid, scrub(exc, 140))
                if not event_driven or sid in c_sids:
                    try:
                        self._scan_task_completion(task, settings, channel, team_flags=team_flags, team_pub=team_pub,
                                                   team_summaries=team_summaries, deploy_records=deploy_records,
                                                   team_stamp_meta=team_stamp_meta, team_ledger_stamps=team_ledger_stamps,
                                                   save_bookkeeping=save_bookkeeping, scan_active=scan_active,
                                                   active_watch_armed=active_watch_armed)
                    except Exception as exc:
                        log.warning('feishu completion scan failed for %s: %s', sid, scrub(exc, 140))
                if sid in deploy_sids:
                    try:
                        self._scan_task_deploy_notices(task, settings, channel, deploy_records=deploy_records,
                                                       save_bookkeeping=save_bookkeeping)
                    except Exception as exc:
                        log.warning('feishu deployment notice scan failed for %s: %s', sid, scrub(exc, 140))
            if has_observer and not event_driven:
                with self._state_lock:
                    self._cold_reconciled = True

            self._reconcile_resolved_questions(active_q_keys, channel)
            self._reconcile_resolved_confirmations(active_c_keys, channel, summary_for=summary_for)
        finally:
            try:
                if state_dirty:
                    self._save_state()
            finally:
                self._scan_lock.release()

    def _collect_questions_for_sid(self, sid, provider, *, status=''):
        found = []
        if provider == 'claude':
            for ticket in claude_waits(self.board).pending(sid, 'question'):
                group = claude_queue.question_group(ticket)
                found.append({
                    'ticket_key': 'claude:%s:%s' % (sid, ticket['id']),
                    'provider': 'claude',
                    'source': 'claude',
                    'session_id': sid,
                    'ticket_id': ticket['id'],
                    'turn_id': ticket['id'],
                    'deadline': ticket.get('deadline'),
                    'questions': group.get('questions') or [],
                    'original_questions': (ticket.get('detail') or {}).get('questions') or [],
                })
        elif provider == 'antigravity':
            for ticket in antigravity_waits(self.board).pending(sid, 'question'):
                group = antigravity_queue.question_group(ticket)
                found.append({
                    'ticket_key': 'antigravity:%s:%s' % (sid, ticket['id']),
                    'provider': 'antigravity',
                    'source': 'antigravity',
                    'session_id': sid,
                    'ticket_id': ticket['id'],
                    'turn_id': ticket['id'],
                    'deadline': ticket.get('deadline'),
                    'questions': group.get('questions') or [],
                    'original_questions': (ticket.get('detail') or {}).get('questions') or [],
                })
        elif provider == 'codex':
            with self.board.lock:
                fstate = self.board.followups.get(sid)
                bridge = fstate.get('bridge') if isinstance(fstate, dict) else None
            if _is_bridge_with_questions(bridge):
                for group in bridge.pending_questions():
                    found.append({
                        'ticket_key': 'codex:%s:%s' % (sid, group['id']),
                        'provider': 'codex',
                        'source': 'codex',
                        'session_id': sid,
                        'ticket_id': str(group['id']),
                        'turn_id': str(group.get('turn_id') or ''),
                        'deadline': None,
                        'questions': group.get('questions') or [],
                        'original_questions': group.get('questions') or [],
                    })
            if not found and status == 'running':
                qsvc = getattr(self.board, 'questions', None)
                if qsvc is not None and callable(getattr(qsvc, 'get', None)):
                    should_probe = True
                    factory = getattr(qsvc, 'client_factory', None)
                    if getattr(factory, '__name__', '') == 'AppIPC':
                        from pathlib import Path as _Path
                        should_probe = (_Path.home() / '.codex' / 'ipc' / 'ipc.sock').exists()
                    if should_probe:
                        try:
                            res = qsvc.get(sid)
                        except Exception:
                            res = None
                        if isinstance(res, dict) and res.get('connected'):
                            for group in res.get('pending') or ():
                                if isinstance(group, dict) and group.get('questions'):
                                    found.append({
                                        'ticket_key': 'codex_app:%s:%s' % (sid, group['id']),
                                        'provider': 'codex',
                                        'source': 'codex_app',
                                        'session_id': sid,
                                        'ticket_id': str(group['id']),
                                        'turn_id': str(group.get('turn_id') or ''),
                                        'deadline': None,
                                        'questions': group.get('questions') or [],
                                        'original_questions': group.get('questions') or [],
                                    })
        return found

    def _collect_pending_questions(self, task, *, team_pub=_UNSET):
        sid = task['session_id']
        provider = task.get('provider') or 'codex'
        found = self._collect_questions_for_sid(sid, provider, status=task.get('status') or '')
        wsid = _team_public(sid, team_pub).get('active_worker_sid')
        if wsid and wsid != sid:
            try:
                with self.board.lock:
                    wtask = dict(self.board.sessions.get(wsid) or {})
                wprov = wtask.get('provider') or 'codex'
                found.extend(self._collect_questions_for_sid(wsid, wprov, status=wtask.get('status') or 'running'))
            except Exception:
                pass
        return found

    def _scan_task_questions(self, task, settings, channel, active_q_keys, *, team_pub=_UNSET):
        sid = task['session_id']
        pending_items = self._collect_pending_questions(task, team_pub=team_pub)
        if not pending_items:
            return
        endpoint = _session_endpoint(self.board, sid, task)
        allow_send = should_notify(
            settings,
            category='question',
            endpoint=endpoint,
            project_name=task.get('project_name'),
            cwd=task.get('cwd'),
        )
        device = self._card_device_label()
        question_context = None
        for item in pending_items:
            tkey = item['ticket_key']
            active_q_keys.add(tkey)
            if not allow_send:
                continue
            with self._state_lock:
                if tkey in self._question_by_ticket:
                    continue
            if question_context is None:
                question_context = self._read_question_context(sid)
            questions = item['questions']
            if not questions:
                continue
            orig_qs = item['original_questions'] or []
            request_id = 'q_' + secrets.token_hex(8)

            q_specs = []
            for qi, q in enumerate(questions):
                if not isinstance(q, dict):
                    continue
                orig_q = orig_qs[qi] if qi < len(orig_qs) and isinstance(orig_qs[qi], dict) else {}
                q_text = str(q.get('question') or orig_q.get('question') or '').strip()
                orig_q_text = str(orig_q.get('question') or q_text)
                is_multi = bool(
                    q.get('multi')
                    or q.get('multiSelect')
                    or q.get('is_multi_select')
                    or orig_q.get('multiSelect')
                    or orig_q.get('is_multi_select')
                    or orig_q.get('isMultiSelect')
                )
                opts = []
                opt_map = {}
                has_other = False
                for oi, raw_opt in enumerate(q.get('options') or ()):
                    if isinstance(raw_opt, str) and raw_opt.strip():
                        label = raw_opt.strip()
                        desc = ''
                        is_other = False
                    elif isinstance(raw_opt, dict) and isinstance(raw_opt.get('label'), str) and raw_opt['label'].strip():
                        label = raw_opt['label'].strip()
                        desc = str(raw_opt.get('description') or '').strip()
                        is_other = bool(raw_opt.get('isOther') or raw_opt.get('is_other'))
                    else:
                        continue
                    if is_other:
                        has_other = True
                        continue
                    if len(opts) >= cards.MAX_OPTIONS:
                        continue
                    oid = str(len(opts))
                    opts.append({'id': oid, 'label': label, 'description': desc, 'is_other': False})
                    opt_map[oid] = label
                q_specs.append({
                    'qid': str(q.get('id') or f'q{qi}'),
                    'question': q_text,
                    'orig_question': orig_q_text,
                    'multi': is_multi,
                    'options': opts,
                    'options_map': opt_map,
                    'has_other': has_other,
                })
            if not q_specs:
                continue

            interactive_multi = (len(q_specs) > 1 or q_specs[0]['multi'])
            card_data = {
                'request_id': request_id,
                'title': self._session_display_title(sid, task, fallback=sid[:8]),
                'host': _host_label(task.get('provider'), endpoint=endpoint),
                'provider': task.get('provider') or '',
                'model': task.get('model') or '',
                'device': device,
                'endpoint': endpoint,
                'project': task.get('project_name') or '',
                'url': session_url(self.board, sid),
                'state': 'pending',
            }
            if question_context:
                card_data['context'] = question_context
            if interactive_multi:
                card_data['questions'] = [
                    {
                        'id': spec['qid'],
                        'question': spec['question'],
                        'multi': spec['multi'],
                        'options': list(spec['options']) + ([{'id': 'other', 'label': '其他', 'is_other': True}] if spec['has_other'] else []),
                    }
                    for spec in q_specs
                ]
                card_data['selected'] = {}
                question_id = q_specs[0]['qid']
                orig_q_text = q_specs[0]['orig_question']
                options_map = q_specs[0]['options_map']
            else:
                spec0 = q_specs[0]
                card_data['question'] = spec0['question']
                card_data['options'] = list(spec0['options'])
                if spec0['has_other']:
                    card_data['has_other'] = True
                question_id = spec0['qid']
                orig_q_text = spec0['orig_question']
                options_map = spec0['options_map']

            try:
                delivery = channel.deliver(Notice('question', card_data), idempotency_key='q:' + tkey)
            except Exception as exc:
                log.warning('feishu question card deliver failed for %s: %s', sid, scrub(exc, 160))
                continue
            record = {
                'request_id': request_id,
                'ticket_key': tkey,
                'provider': item['provider'],
                'source': item.get('source') or item['provider'],
                'session_id': item.get('session_id') or sid,
                'ticket_id': item['ticket_id'],
                'turn_id': item.get('turn_id') or '',
                'question_id': question_id,
                'original_question': orig_q_text,
                'options_map': options_map,
                'q_specs': q_specs,
                'interactive_multi': interactive_multi,
                'selected': {},
                'card_data': card_data,
                'delivery': delivery,
                'state': 'pending',
                'deadline': item['deadline'],
                'created_at': self._clock(),
            }
            with self._state_lock:
                self._questions[request_id] = record
                self._question_by_ticket[tkey] = request_id

    def _scan_task_confirmations(self, task, settings, channel, active_c_keys, *, team_pub=_UNSET):
        """Push interactive confirmation cards for requirement-restatement gates and team checkpoints."""
        sid = task['session_id']
        endpoint = _session_endpoint(self.board, sid, task)
        with self.board.lock:
            fstate = dict(self.board.followups.get(sid) or {})

        items = []
        if task.get('status') == 'completed' and fstate.get('status') == 'completed' and fstate.get('confirmation_pending'):
            req_tag = str(fstate.get('client_request_id') or task.get('turn_id') or int(fstate.get('updated_at') or 0))
            final_msg = self._read_final_message(sid)
            if final_msg is _UNREADABLE:
                final_msg = None
            summary = _card_summary((final_msg or {}).get('text') or fstate.get('original_prompt') or '请确认上方模型对需求的复述后开始执行。', 2000)
            items.append({
                'ckey': 'confirm:%s:%s' % (sid, req_tag),
                'mode': 'restatement',
                'summary': summary,
            })

        tpub = _team_public(sid, team_pub)
        cp = tpub.get('checkpoint')
        if teams.checkpoint_requires_human(cp):
            cp_dict = cp if isinstance(cp, dict) else {}
            cp_id = cp_dict.get('checkpoint_id')
            cp_tag = str(cp_id or cp_dict.get('id') or tpub.get('round') or tpub.get('updated_at') or 'cp')
            cp_kind = cp_dict.get('kind') or ''
            cp_summary = (
                (
                    cp_dict.get('feishu_summary')
                    or cp_dict.get('summary')
                    or cp_dict.get('message')
                    or cp_dict.get('prompt')
                    or cp_dict.get('reason')
                    or ''
                )
                if isinstance(cp, dict) else str(cp)
            ) or ('设计方案已就绪，确认后将开始编码实现。' if cp_kind == 'design_confirm'
                  else '当前协同阶段已完成，确认后继续推进下一阶段。')
            items.append({
                'ckey': 'checkpoint:%s:%s' % (sid, cp_tag),
                'mode': 'checkpoint',
                'summary': _card_summary(cp_summary, 2000),
                'checkpoint_id': cp_id,
                'checkpoint_kind': cp_kind or None,
            })

        if not items:
            return
        allow_send = should_notify(
            settings,
            category='question',
            endpoint=endpoint,
            project_name=task.get('project_name'),
            cwd=task.get('cwd'),
        )
        device = self._card_device_label()
        delivered_any = False
        for item in items:
            ckey = item['ckey']
            active_c_keys.add(ckey)
            if not allow_send:
                continue
            with self._state_lock:
                if ckey in self._confirmation_by_key or ckey in (self._state.get('sent_confirmation_keys') or {}):
                    continue
            request_id = 'cfm_' + secrets.token_hex(8)
            card_data = {
                'request_id': request_id,
                'mode': item['mode'],
                'summary': item['summary'],
                'title': self._session_display_title(sid, task, fallback=sid[:8]),
                'host': _host_label(task.get('provider'), endpoint=endpoint),
                'provider': task.get('provider') or '',
                'model': task.get('model') or '',
                'device': device,
                'endpoint': endpoint,
                'project': task.get('project_name') or '',
                'url': session_url(self.board, sid),
                'state': 'pending',
            }
            if item.get('checkpoint_kind'):
                card_data['checkpoint_kind'] = item['checkpoint_kind']
            try:
                delivery = channel.deliver(Notice('confirmation', card_data), idempotency_key='cfm:' + ckey)
            except Exception as exc:
                log.warning('feishu confirmation card deliver failed for %s: %s', sid, scrub(exc, 160))
                continue
            created_at = self._clock()
            record = {
                'request_id': request_id,
                'ckey': ckey,
                'session_id': sid,
                'mode': item['mode'],
                'checkpoint_id': item.get('checkpoint_id'),
                'checkpoint_kind': item.get('checkpoint_kind'),
                'card_data': card_data,
                'delivery': delivery,
                'state': 'pending',
                'created_at': created_at,
            }
            with self._state_lock:
                self._confirmations[request_id] = record
                self._confirmation_by_key[ckey] = request_id
                self._state.setdefault('sent_confirmation_keys', {})[ckey] = created_at
            delivered_any = True
        if delivered_any:
            self._save_state()

    def _scan_task_stage_notices(self, task, settings, channel, *, team_pub=_UNSET):
        """Push non-blocking long-running stage duration reminders without pausing the team."""
        sid = task['session_id']
        tpub = _team_public(sid, team_pub)
        if tpub.get('status') != 'running':
            return
        notice = tpub.get('stage_duration_notice')
        if not isinstance(notice, dict):
            return
        notice_id = str(notice.get('notice_id') or '').strip()
        notice_text = str(notice.get('text') or '').strip()
        if not notice_id or not notice_text:
            return
        nkey = 'stage_notice:%s:%s' % (sid, notice_id)
        with self._state_lock:
            if nkey in self._delivered_stage_notices:
                return
        endpoint = _session_endpoint(self.board, sid, task)
        allow_send = any(
            should_notify(
                settings,
                category=cat,
                endpoint=endpoint,
                project_name=task.get('project_name'),
                cwd=task.get('cwd'),
            )
            for cat in ('completion', 'question')
        )
        if not allow_send:
            return
        title = self._session_display_title(sid, task, fallback=sid[:8])
        project = str(task.get('project_name') or '').strip()
        device = self._card_device_label()
        url = session_url(self.board, sid)
        lines = [notice_text]
        meta_parts = [p for p in (project, device) if p]
        if meta_parts:
            lines.append('来源：' + ' · '.join(meta_parts))
        if url:
            lines.append('看板直达：' + url)
        try:
            channel.deliver(
                Notice('text', {
                    'title': cards.clip('长任务进度提醒 · ' + title, 64),
                    'text': '\n'.join(lines),
                    'as_card': True,
                }),
                idempotency_key=nkey,
            )
        except Exception as exc:
            log.warning('feishu stage notice deliver failed for %s: %s', sid, scrub(exc, 160))
            return
        with self._state_lock:
            self._delivered_stage_notices[nkey] = self._clock()
            if len(self._delivered_stage_notices) > 512:
                oldest = next(iter(self._delivered_stage_notices))
                self._delivered_stage_notices.pop(oldest, None)

    def _scan_task_deploy_notices(self, task, settings, channel, *, deploy_records=None, save_bookkeeping=None):
        """Send the saved deployment result independently of dialogue completion."""
        sid = task['session_id']
        if deploy_records is None:
            deploy_records, _ = self._deployment_scan_records()
        record = deploy_records.get(sid) or {}
        notice = (record.get('meta') or {}).get('deploy_terminal_notice')
        if not (key := _deploy_notice_key(sid, notice)):
            return
        with self._state_lock:
            sent = self._state.setdefault('deploy_notice_keys', {})
            if key in sent:
                return
            historical = notice['at'] < (self._state.get('started_at') or 0)
            if historical:
                sent[key] = notice['at']
        if historical:
            (save_bookkeeping or self._save_state)()
            return
        category = 'error' if notice['batch_state'] == 'blocked' else 'completion'
        if not should_notify(
                settings, category=category, endpoint=_session_endpoint(self.board, sid, task),
                project_name=task.get('project_name'), cwd=task.get('cwd')):
            return
        fallback = {
            'canceled': '自动回调已取消。',
            'failed': '自动回调派发失败。',
            'superseded': '自动回调已由更新的部署批次接替。',
        }
        data = {
            'title': self._session_display_title(sid, task, fallback=sid[:8]),
            'batch_seq': notice.get('batch_seq'),
            'batch_state': notice['batch_state'],
            'callback_explanation': _DEPLOY_CALLBACK_REASON_TEXT.get(notice.get('reason'), fallback[notice['callback_state']]),
            'summary': scrub(notice.get('summary') or '请在原会话查看部署回执。', 360),
            'url': session_url(self.board, sid),
        }
        channel.deliver(Notice('deploy_result', data), idempotency_key='deploy:' + key)
        with self._state_lock:
            self._state.setdefault('deploy_notice_keys', {})[key] = notice['at']
        self._save_state()

    def _infer_checkpoint_resolution(self, record, *, team_pub=_UNSET):
        if record.get('checkpoint_kind') != 'design_confirm':
            return 'confirmed'
        sid = record['session_id']
        expected_cp_id = record.get('checkpoint_id')
        try:
            tpub = _team_public(sid, team_pub)
            entries = teams.list_ledger_entries(sid) or []
        except Exception:
            return 'expired'

        confirm_entries = [
            e for e in entries
            if isinstance(e, dict) and e.get('entry_kind') == 'user_confirmation'
        ]
        if expected_cp_id:
            for entry in reversed(confirm_entries):
                meta = entry.get('meta') or {}
                if meta.get('checkpoint_id') != expected_cp_id:
                    continue
                mkind = meta.get('kind')
                if mkind == 'design_confirm_approved':
                    return 'confirmed'
                if mkind == 'design_confirm_dismissed':
                    return 'cancelled'
        else:
            for entry in reversed(confirm_entries):
                meta = entry.get('meta') or {}
                mkind = meta.get('kind')
                if mkind == 'design_confirm_approved':
                    return 'confirmed'
                if mkind == 'design_confirm_dismissed':
                    return 'cancelled'
                break

        if (tpub.get('status') or '') == 'idle':
            return 'cancelled'
        return 'expired'

    def _reconcile_resolved_confirmations(self, active_c_keys, channel, *, summary_for=None):
        to_update = []
        with self._state_lock:
            pending_records = [r for r in self._confirmations.values() if r['state'] == 'pending']
        for record in pending_records:
            if record['ckey'] in active_c_keys:
                continue
            sid = record['session_id']
            with self.board.lock:
                fstate = dict(self.board.followups.get(sid) or {})
            if record['mode'] == 'restatement':
                if fstate.get('confirmation_stage') == 'executing' or fstate.get('status') in ('starting', 'running'):
                    final_state = 'confirmed'
                elif fstate.get('status') == 'canceled':
                    final_state = 'cancelled'
                else:
                    final_state = 'expired'
            else:
                final_state = self._infer_checkpoint_resolution(
                    record, team_pub=summary_for(sid) if summary_for else _UNSET,
                )
            with self._state_lock:
                if record['state'] != 'pending':
                    continue
                record['state'] = final_state
                record['card_data'] = dict(record['card_data'], state=final_state, decided_via='local')
                to_update.append((record['delivery'], dict(record['card_data'])))
        for delivery, card_data in to_update:
            try:
                channel.update(delivery, Notice('confirmation', card_data))
            except Exception as exc:
                log.warning('feishu confirmation card sync update failed: %s', scrub(exc, 160))

    def _infer_question_resolution(self, record):
        provider = record['provider']
        sid = record['session_id']
        ticket_id = record['ticket_id']
        now = self._clock()
        if provider in ('claude', 'antigravity'):
            waits = claude_waits(self.board) if provider == 'claude' else antigravity_waits(self.board)
            with waits.lock:
                ticket = waits.tickets.get(ticket_id)
                was_closed = ticket_id in waits.closed
            if isinstance(ticket, dict) and ticket.get('result') is not None:
                res = ticket['result']
                if isinstance(res, dict) and res:
                    ans = '、'.join(str(v) for v in res.values())
                else:
                    ans = str(res)
                return 'answered', ans, 'local'
            with self._state_lock:
                recent_board = sid in self._recent_board_answered
            if recent_board:
                return 'answered', '已在看板回答', 'local'
            if was_closed:
                return 'cancelled', '', None
            if isinstance(record.get('deadline'), (int, float)) and now > record['deadline']:
                return 'expired', '', None
            return 'answered', '已在看板回答', 'local'
        # Codex bridge question disappeared: either answered on board or turn interrupted/finished.
        with self._state_lock:
            recent_board = sid in self._recent_board_answered
        if recent_board:
            return 'answered', '已在看板回答', 'local'
        with self.board.lock:
            task = self.board.sessions.get(sid) or {}
            status = task.get('status')
        if status == 'running':
            return 'answered', '已在看板回答', 'local'
        return 'answered', '已在看板处理', 'local'

    def _reconcile_resolved_questions(self, active_q_keys, channel):
        to_update = []
        with self._state_lock:
            pending_records = [r for r in self._questions.values() if r['state'] == 'pending']
        for record in pending_records:
            if record['ticket_key'] in active_q_keys:
                continue
            final_state, final_answer, final_via = self._infer_question_resolution(record)
            with self._state_lock:
                if record['state'] != 'pending':
                    continue
                record['state'] = final_state
                record['card_data'] = dict(
                    record['card_data'],
                    state=final_state,
                    answer=final_answer,
                    answered_via=final_via,
                )
                to_update.append((record['delivery'], dict(record['card_data'])))
        for delivery, card_data in to_update:
            try:
                channel.update(delivery, Notice('question', card_data))
            except Exception as exc:
                log.warning('feishu question card sync update failed: %s', scrub(exc, 160))

    def _completion_source_sig(self, sid, task, *, team_flags=None, team_stamp_meta=None, team_ledger_stamps=None):
        """Cheap non-blocking file/ledger signature without triggering directory walks or transcript parses."""
        parts = []
        if team_flags is not None:
            team_ids, history_ids, _ = team_flags
            if sid in team_ids or sid in history_ids:
                if team_ledger_stamps is not None:
                    stamp = team_ledger_stamps.get(sid, teams.EMPTY_LEDGER_STAMP)
                else:
                    try:
                        stamp = teams.ledger_stamp(sid)
                    except Exception:
                        stamp = None
                if stamp is not None:
                    parts.append(('team', stamp, team_stamp_meta.get(sid) if team_stamp_meta is not None else None))
        provider = task.get('provider') or 'codex'
        stores = vars(self.board)
        path = None
        if provider == 'antigravity':
            path = (stores.get('antigravity_transcripts') or {}).get(sid)
        elif provider == 'claude':
            path = (stores.get('claude_transcripts') or {}).get(sid)
        elif provider == 'codex':
            path = (stores.get('rollout_paths') or {}).get(sid)
        if path:
            try:
                st = Path(path).stat()
                parts.append(('file', str(path), st.st_ino, st.st_mtime_ns, st.st_size))
            except OSError:
                parts.append(('file_missing', str(path)))
        return tuple(parts) if parts else None

    def _is_design_dismissed_turn(self, sid, task, *, team_flags=None, team_pub=_UNSET, ledger_stamp=None):
        """True when a completed team turn ended via design_confirm dismissal (no coding executed)."""
        if task.get('last_event') == 'team_design_dismissed':
            return True
        if team_flags is not None and sid not in team_flags[0] and sid not in team_flags[1]:
            return False
        if _team_public(sid, team_pub).get('status') != 'idle':
            return False
        cached = self._design_dismissal_cache.get(sid)
        if ledger_stamp is not None and cached is not None and cached[0] == ledger_stamp:
            return cached[1]
        try:
            entries = teams.list_ledger_entries(sid) or []
        except Exception:
            return False
        dismissed_seq = None
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            if entry.get('entry_kind') == 'user_confirmation':
                meta = entry.get('meta') or {}
                if meta.get('kind') == 'design_confirm_dismissed':
                    dismissed_seq = entry.get('seq')
                break
        dismissed = dismissed_seq is not None
        if dismissed:
            for entry in reversed(entries):
                if not isinstance(entry, dict):
                    continue
                seq = entry.get('seq')
                if isinstance(seq, int) and seq <= dismissed_seq:
                    break
                if entry.get('entry_kind') in ('user', 'assistant', 'summary', 'role_reply', 'team_summary'):
                    dismissed = False
                    break
        if ledger_stamp is not None and entries:
            self._design_dismissal_cache[sid] = ledger_stamp, dismissed
            if len(self._design_dismissal_cache) > 512:
                self._design_dismissal_cache.pop(next(iter(self._design_dismissal_cache)))
        return dismissed

    def _scan_task_completion(self, task, settings, channel, *, team_flags=None, team_pub=_UNSET,
                              team_summaries=None, deploy_records=None, team_stamp_meta=None, team_ledger_stamps=None,
                              save_bookkeeping=None, scan_active=None, active_watch_sids=None, active_watch_armed=None):
        from tatai.core import cli_restart_resume
        from tatai.web.handlers.worktree import session_completion_suppression_state, watch_handoff_suppressed

        sid = task['session_id']
        save_bookkeeping = save_bookkeeping or self._save_state
        try:
            from tatai.core import team_orchestrator
            if team_orchestrator.is_team_run_active(sid):
                status = 'running'
            else:
                status = task.get('status')
        except Exception:
            status = task.get('status')
        tpub = {}
        wt_suppression = None
        if status == 'completed':
            if team_pub is _UNSET and team_summaries is not None and sid in team_summaries:
                team_pub = team_summaries[sid]['public']
            tpub = _team_public(sid, team_pub) if team_flags is None or sid in team_flags[0] else {}
            if (tpub.get('status') == 'running' or (tpub.get('status') == 'paused_checkpoint'
                    and teams.is_auto_resume_checkpoint(tpub.get('checkpoint')))):
                status = 'running'
        if status == 'completed' and not task.get('last_error'):
            with self.board.lock:
                followup = self.board.followups.get(sid) or {}
                followup_active = (followup.get('status') in {'starting', 'running', 'waiting_relay', 'waiting_session'}
                                   and not followup.get('confirmation_pending'))
            if followup_active or cli_restart_resume.has_pending_cli_restart_resume(self.board, sid):
                status = 'running'
        if status == 'completed':
            wt_suppression = session_completion_suppression_state(
                self.board, sid, task, records=deploy_records, allow_prepare=False)
            if wt_suppression == 'running':
                status = 'running'
        if status == 'running':
            changed = False
            with self._state_lock:
                self._completion_scan_fp.pop(sid, None)
                active = self._state.setdefault('active_sessions', [])
                if sid not in active:
                    active.append(sid)
                    if scan_active is not None and scan_active[0] is active:
                        scan_active[1].add(sid)
                    changed = True
            if changed:
                save_bookkeeping()
            return
        if status != 'completed':
            return

        # Pre-coding design_confirm checkpoint: interactive confirmation card already handles the pause;
        # skip emitting a duplicate green completion card while awaiting user approval.
        watch_armed_at = None
        active_watch = False
        if active_watch_armed is not None:
            watch_armed_at = active_watch_armed.get(sid)
        elif active_watch_sids is not None:
            active_watch = sid in active_watch_sids
        else:
            watch_armed_at = schedule_store.session_watch_armed_at(sid)
        checkpoint = tpub.get('checkpoint')
        watch_handoff = watch_handoff_suppressed(
            task, watch_armed_at=watch_armed_at, active_watch=active_watch, team=tpub,
        ) and not (
            task.get('last_error') or task.get('needs_input') or task.get('needs_approval')
            or int(task.get('pending_approvals') or 0) > 0 or task.get('awaiting')
            or teams.checkpoint_requires_human(checkpoint) or (tpub.get('final_gate_state') or {}).get('status') == 'fuse_warning'
        )
        if (tpub.get('status') == 'paused_checkpoint' and isinstance(checkpoint, dict)
                and checkpoint.get('kind') == 'design_confirm'):
            changed = False
            with self._state_lock:
                active = self._state.setdefault('active_sessions', [])
                if sid in active:
                    active.remove(sid)
                    if scan_active is not None and scan_active[0] is active:
                        scan_active[1].discard(sid)
                    changed = True
            if changed:
                save_bookkeeping()
            return

        now = self._clock()
        if _historical_activity(task, now):
            with self._state_lock:
                active = self._state['active_sessions']
                # Use the pass's index for cold candidates. Seeding can replace the list.
                active_lookup = scan_active[1] if scan_active is not None and scan_active[0] is active else active
                if self._state['last_completion_keys'].get(sid) is None and sid not in active_lookup:
                    return
        source_sig = self._completion_source_sig(
            sid, task, team_flags=team_flags, team_stamp_meta=team_stamp_meta, team_ledger_stamps=team_ledger_stamps,
        )
        scan_fp = (
            task.get('status'),
            task.get('updated_at'),
            task.get('last_activity_at'),
            task.get('completed_at'),
            task.get('turn_id'),
            task.get('last_event'),
            task.get('last_error'),
            source_sig,
        )
        last_act = task.get('last_activity_at') or task.get('updated_at') or 0
        is_historical_idle = isinstance(last_act, (int, float)) and last_act > 0 and (now - last_act) > 120
        with self._state_lock:
            keys = self._state.setdefault('last_completion_keys', {})
            active = self._state.setdefault('active_sessions', [])
            if (
                sid in keys
                and sid not in active
                and self._completion_scan_fp.get(sid) == scan_fp
                and (source_sig is not None or is_historical_idle)
            ):
                return

        final_msg = self._read_final_message(sid)
        if final_msg is _UNREADABLE:
            return  # e.g. a full disk failing reads: judge this turn on a later scan, never on a guess
        key = _completion_key(task, final_msg)
        with self._state_lock:
            keys = self._state.setdefault('last_completion_keys', {})
            previous = keys.get(sid)
            active = self._state.setdefault('active_sessions', [])
            was_active = sid in active
            if previous == key and not ((watch_handoff or wt_suppression == 'silent_conflict') and was_active):
                if not was_active:
                    self._completion_scan_fp[sid] = scan_fp
                return
            if previous is not None and not was_active and final_msg is None and not task.get('last_error'):
                # An already-notified session whose answer briefly reads as missing (an empty or failing
                # read) is not a new completion: re-keying it would send its old card again and again.
                self._completion_scan_fp[sid] = scan_fp
                return
            started_at = self._state.get('started_at') or 0
            if (previous is None and not was_active
                    and task.get('created_at', 0) < started_at):
                keys[sid] = key
                self._completion_scan_fp[sid] = scan_fp
                save_bookkeeping()
                return

        # Remember intermediate replies so the same turn stays quiet after a watch is canceled.
        with self.board.lock:
            fstate_now = self.board.followups.get(sid)
            awaiting_confirm = bool(isinstance(fstate_now, dict) and fstate_now.get('confirmation_pending'))
        ledger_stamp = team_ledger_stamps.get(sid) if team_ledger_stamps is not None else None
        if wt_suppression == 'silent_conflict' or watch_handoff or awaiting_confirm or self._is_design_dismissed_turn(
            sid, task, team_flags=team_flags, team_pub=tpub, ledger_stamp=ledger_stamp,
        ):
            with self._state_lock:
                self._state.setdefault('last_completion_keys', {})[sid] = key
                self._completion_scan_fp[sid] = scan_fp
                active = self._state.setdefault('active_sessions', [])
                if sid in active:
                    active.remove(sid)
                    if scan_active is not None and scan_active[0] is active:
                        scan_active[1].discard(sid)
            save_bookkeeping()
            return

        failed = bool(task.get('last_error'))
        category = 'error' if failed else 'completion'
        endpoint = _session_endpoint(self.board, sid, task)
        allowed = should_notify(
            settings,
            category=category,
            endpoint=endpoint,
            project_name=task.get('project_name'),
            cwd=task.get('cwd'),
        )
        if not allowed:
            with self._state_lock:
                self._state.setdefault('last_completion_keys', {})[sid] = key
                active = self._state.setdefault('active_sessions', [])
                if sid in active:
                    active.remove(sid)
                    if scan_active is not None and scan_active[0] is active:
                        scan_active[1].discard(sid)
            save_bookkeeping()
            return

        with self._state_lock:
            cards_map = self._state.setdefault('completion_cards', {})
            prev_card = dict(cards_map.get(sid) or {})

        merge_window = self._merge_seconds()
        recent = bool(prev_card.get('message_id') and (now - prev_card.get('at', 0)) < merge_window)
        count = int(prev_card.get('count', 1)) + 1 if recent else 1

        step = (final_msg or {}).get('next_step') if isinstance(final_msg, dict) else None
        recap = step.get('recap') if isinstance(step, dict) else ''
        if failed:
            summary_text = _card_summary(task.get('last_error') or '', 2000)
        else:
            summary_text = _card_summary(recap or (final_msg or {}).get('text') or '', 2400)
        note = ('10 分钟内第 %d 次完成' % count) if count > 1 else ''
        url = session_url(self.board, sid)
        host = _host_label(task.get('provider'), endpoint=endpoint)
        device = self._card_device_label()
        card_data = {
            'title': self._session_display_title(sid, task, fallback=sid[:8]),
            'host': host,
            'provider': task.get('provider') or '',
            'model': task.get('model') or '',
            'device': device,
            'endpoint': endpoint,
            'project': task.get('project_name') or '',
            'summary': summary_text,
            'url': url,
            'failed': failed,
            'duration': _duration_text(task.get('last_turn_duration_ms')),
            'tokens': _tokens_text(task.get('last_turn_tokens')),
            'note': note,
        }
        with self.board.lock:
            live_task = getattr(self.board, 'sessions', {}).get(sid)
            if (
                sid in getattr(self.board, 'excluded_sessions', ())
                or (isinstance(live_task, dict) and observed_sessions.is_ignored_background_session(live_task))
                or observed_sessions.is_ignored_background_session(task)
            ):
                return
        # Only managed candidates (or direct callers without a snapshot) pay for a fresh row read.
        if not failed and (deploy_records is None or (isinstance(deploy_records, dict) and sid in deploy_records)):
            late_suppression = session_completion_suppression_state(
                self.board, sid, task, record=None, records=None, allow_prepare=True)
            if late_suppression in {'running', 'silent_conflict'}:
                with self._state_lock:
                    active = self._state.setdefault('active_sessions', [])
                    if late_suppression == 'running':
                        self._completion_scan_fp.pop(sid, None)
                        if sid not in active:
                            active.append(sid)
                            if scan_active is not None and scan_active[0] is active:
                                scan_active[1].add(sid)
                    else:
                        self._state.setdefault('last_completion_keys', {})[sid] = key
                        self._completion_scan_fp[sid] = scan_fp
                        if sid in active:
                            active.remove(sid)
                            if scan_active is not None and scan_active[0] is active:
                                scan_active[1].discard(sid)
                save_bookkeeping()
                return
        try:
            delivery = channel.deliver(Notice('completion', card_data), idempotency_key='done:%s:%s' % (sid, key[:24]))
        except Exception as exc:
            log.warning('feishu completion card deliver failed for %s: %s', sid, scrub(exc, 160))
            return

        with self._state_lock:
            self._state.setdefault('last_completion_keys', {})[sid] = key
            active = self._state.setdefault('active_sessions', [])
            if sid in active:
                active.remove(sid)
                if scan_active is not None and scan_active[0] is active:
                    scan_active[1].discard(sid)
            self._state.setdefault('completion_cards', {})[sid] = {
                'message_id': delivery.message_id,
                'at': now,
                'count': count,
                'title': card_data['title'],
                'host': host,
                'provider': card_data['provider'],
                'model': card_data['model'],
                'device': device,
                'project': card_data['project'],
                'url': url,
            }
        self._save_state()

        if recent and prev_card.get('message_id') and prev_card['message_id'] != delivery.message_id:
            folded = {
                'title': card_data['title'] or prev_card.get('title'),
                'host': prev_card.get('host') or host,
                'provider': prev_card.get('provider') or card_data['provider'],
                'model': prev_card.get('model') or card_data['model'],
                'device': prev_card.get('device') or device,
                'project': prev_card.get('project') or card_data['project'],
                'url': url,
                'superseded': True,
            }
            try:
                channel.update(Delivery('feishu', prev_card['message_id']), Notice('completion', folded))
            except Exception as exc:
                log.warning('feishu fold earlier card failed for %s: %s', sid, scrub(exc, 160))
