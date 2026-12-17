"""Per-endpoint permission tier configuration, session overrides, and Board wiring (decisions.md D7).

Configuration covers the seven endpoints defined in ``tatai.core.approvals.model.ENDPOINTS``:
``claude_app``, ``claude_cli``, ``codex_app``, ``codex_cli``, ``antigravity_app``,
``antigravity_cli``, and ``trae``. Allowed tiers per endpoint are read from
``tatai.hosts.registry.get_registry().endpoint_capabilities(ep)``.

Smooth transition rule:
- When ``DATA_DIR/permissions.json`` does not exist yet (legacy installs or existing
  automated tests), ``configured`` is ``False`` and runtime tiers fall back to ``turbo``
  for configurable endpoints (and ``host`` for host-managed endpoints ``antigravity_app``
  and ``trae``), so existing workflows and tests remain unaffected.
- Onboarding / settings UI should consult ``recommended_tiers`` (``ask`` for configurable
  endpoints, ``host`` for fixed ones) and never preselect ``turbo``.
- Once configured via ``PUT /api/permissions``, every endpoint's tier is validated
  against that endpoint's ``capabilities()['permission_tiers']``.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import errno
from http.server import HTTPServer
import json
import os
from pathlib import Path
import secrets
import stat
import threading

from tatai import paths
from tatai.core.approvals import model as approval_model
from tatai.core.approvals import policy as approval_policy
from tatai.core.approvals import store as approval_store
from tatai.hosts import registry as host_registry
from tatai.hosts.origins import resolve_session_origin

PERMISSIONS_FILENAME = 'permissions.json'
APPROVALS_FILENAME = 'approvals.json'
FORMAT_VERSION = 1
MAX_TTL_SECONDS = 7 * 24 * 3600

_UNSET = object()
_scheduled_launch = ContextVar('scheduled_session_launch', default=False)

TIER_OPTIONS = (
    {
        'id': approval_policy.ASK,
        'label': '每次询问',
        'description': '执行命令或修改文件前在看板发起审批',
    },
    {
        'id': approval_policy.AUTO_EDIT,
        'label': '自动放行编辑',
        'description': '工作区内文件编辑自动通过，命令与工作区外改动仍需审批',
    },
    {
        'id': approval_policy.TURBO,
        'label': '完全免授权',
        'description': '自动执行全部操作，仅在模型主动提问或触发安全底线时询问',
    },
    {
        'id': approval_policy.HOST,
        'label': '沿用宿主设置',
        'description': '该端由宿主自身处理权限，看板不接管审批',
    },
)

REMOTE_CAP_OPTIONS = (
    {
        'id': None,
        'label': '不限制',
        'description': '远程设备与本机权限相同',
    },
    {
        'id': approval_policy.DENY_ONLY,
        'label': '仅允许拒绝',
        'description': '远程设备只能拒绝审批请求，不能放行',
    },
    {
        'id': approval_policy.ASK,
        'label': '最高「每次询问」',
        'description': '远程设备只能批准「每次询问」档位的请求',
    },
    {
        'id': approval_policy.AUTO_EDIT,
        'label': '最高「自动放行编辑」',
        'description': '远程设备可批准「每次询问」与「自动放行编辑」档位的请求',
    },
    {
        'id': approval_policy.TURBO,
        'label': '最高「完全免授权」',
        'description': '远程设备可批准所有档位的请求',
    },
)


def _atomic_write_json(path, payload):
    """Atomically write JSON to ``path`` with 0600 permissions (no symlink following)."""
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        existing = os.lstat(str(target))
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
            raise PermissionError(f'refusing unsafe permissions file target: {target}')
    except FileNotFoundError:
        pass
    temporary = target.with_name(f'.{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    fd = os.open(str(temporary), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            fd = -1
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    os.replace(str(temporary), str(target))


def _registry_for(board=None, registry=None):
    if registry is not None:
        return registry
    board_reg = getattr(board, 'host_registry', None)
    if isinstance(board_reg, host_registry.HostRegistry):
        return board_reg
    return host_registry.get_registry()


def _endpoint_cap(endpoint, *, registry=None, board=None, data_dir=None):
    reg = _registry_for(board=board, registry=registry)
    return reg.endpoint_capabilities(endpoint, board=board, data_dir=data_dir)


def _allowed_tiers(endpoint, *, registry=None, board=None, data_dir=None):
    reg = _registry_for(board=board, registry=registry)
    lookup = getattr(reg, 'endpoint_permission_tiers', None)
    if callable(lookup):
        return lookup(endpoint, board=board, data_dir=data_dir)
    cap = _endpoint_cap(endpoint, registry=reg, board=board, data_dir=data_dir)
    raw = cap.get('permission_tiers') or ()
    return tuple(raw)


def _default_runtime_tiers(*, registry=None, board=None, data_dir=None):
    """Fallback tiers when permissions.json does not yet exist: turbo for configurable, host for fixed."""
    tiers = {}
    for ep in approval_model.ENDPOINTS:
        allowed = _allowed_tiers(ep, registry=registry, board=board, data_dir=data_dir)
        if allowed == (approval_policy.HOST,):
            tiers[ep] = approval_policy.HOST
        elif approval_policy.TURBO in allowed:
            tiers[ep] = approval_policy.TURBO
        elif allowed:
            tiers[ep] = allowed[0]
        else:
            tiers[ep] = approval_policy.HOST
    return tiers


class PermissionSettings:
    """Thread-safe permission configuration across the seven endpoints plus per-session overrides."""

    def __init__(self, path=None, *, registry=None, board=None):
        self.path = Path(path) if path is not None else None
        self._registry = registry
        self._board = board
        self._lock = threading.RLock()
        self.load_error = None
        self.persist_error = None
        self.revision = 0
        self._configured = False
        self._tiers = _default_runtime_tiers(registry=registry, board=board)
        self._remote_cap = None
        self._ttl_by_endpoint = {}
        self._allow_remote_settings = False
        self._session_overrides = {}
        self._load()

    def _data_dir(self):
        return self.path.parent if self.path is not None else paths.DATA_DIR

    def allowed_tiers(self, endpoint):
        if endpoint not in approval_model.ENDPOINTS:
            return ()
        return _allowed_tiers(endpoint, registry=self._registry, board=self._board, data_dir=self._data_dir())

    def _load(self):
        if self.path is None:
            return
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        try:
            fd = os.open(str(self.path), flags)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                self.load_error = 'refusing symlinked permissions file'
                return
            self.load_error = str(exc)[:300]
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                self.load_error = 'refusing unsafe permissions file'
                return
            if info.st_size > 1024 * 1024:
                raise ValueError('permissions file too large')
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                fd = -1
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError('permissions root must be an object')
        except (OSError, ValueError) as exc:
            self.load_error = str(exc)[:300]
            return
        finally:
            if fd >= 0:
                os.close(fd)
        configured = bool(data.get('configured', False))
        raw_tiers = data.get('tiers') if isinstance(data.get('tiers'), dict) else {}
        tiers = _default_runtime_tiers(registry=self._registry, board=self._board, data_dir=self._data_dir())
        for ep in approval_model.ENDPOINTS:
            allowed = self.allowed_tiers(ep)
            chosen = raw_tiers.get(ep)
            if isinstance(chosen, str) and chosen in allowed:
                tiers[ep] = chosen
            elif allowed == (approval_policy.HOST,):
                tiers[ep] = approval_policy.HOST
            elif configured and approval_policy.ASK in allowed:
                tiers[ep] = approval_policy.ASK
        raw_cap = data.get('remote_cap')
        remote_cap = raw_cap if raw_cap in approval_policy.CAPS else None
        raw_ttl = data.get('ttl_by_endpoint') if isinstance(data.get('ttl_by_endpoint'), dict) else {}
        ttl_map = {}
        for ep, value in raw_ttl.items():
            if (
                ep in approval_model.ENDPOINTS
                and not isinstance(value, bool)
                and isinstance(value, (int, float))
                and 0 < float(value) <= MAX_TTL_SECONDS
            ):
                ttl_map[ep] = float(value)
        raw_overrides = data.get('session_overrides') if isinstance(data.get('session_overrides'), dict) else {}
        overrides = {
            sid: tier
            for sid, tier in raw_overrides.items()
            if isinstance(sid, str) and sid and tier in approval_policy.TIERS
        }
        with self._lock:
            self._configured = configured
            self._tiers = tiers
            self._remote_cap = remote_cap
            self._ttl_by_endpoint = ttl_map
            self._allow_remote_settings = bool(data.get('allow_remote_settings', False))
            self._session_overrides = overrides

    def _persist_locked(self):
        if self.path is None:
            return
        payload = {
            'version': FORMAT_VERSION,
            'configured': self._configured,
            'tiers': {ep: self._tiers[ep] for ep in approval_model.ENDPOINTS},
            'remote_cap': self._remote_cap,
            'ttl_by_endpoint': dict(self._ttl_by_endpoint),
            'allow_remote_settings': self._allow_remote_settings,
            'session_overrides': dict(self._session_overrides),
        }
        try:
            _atomic_write_json(self.path, payload)
            self.persist_error = None
        except OSError as exc:
            self.persist_error = str(exc)[:300]
            raise

    @property
    def configured(self):
        with self._lock:
            return self._configured

    @property
    def allow_remote_settings(self):
        with self._lock:
            return self._allow_remote_settings

    def remote_cap(self):
        with self._lock:
            return self._remote_cap

    def ttl_by_endpoint(self):
        with self._lock:
            return dict(self._ttl_by_endpoint)

    def ttl_for(self, endpoint):
        with self._lock:
            val = self._ttl_by_endpoint.get(endpoint)
            return float(val) if val and float(val) > 0 else float(approval_store.DEFAULT_TTL)

    def tier_for_endpoint(self, endpoint):
        with self._lock:
            if endpoint in self._tiers:
                return self._tiers[endpoint]
        return approval_policy.HOST

    def session_override(self, session_id):
        if not session_id:
            return None
        with self._lock:
            return self._session_overrides.get(session_id)

    def list_snapshot(self):
        """Return detached permission maps for one session list projection."""
        allowed_by_ep = {ep: self.allowed_tiers(ep) for ep in approval_model.ENDPOINTS}
        with self._lock:
            return allowed_by_ep, dict(self._tiers), dict(self._session_overrides)

    def effective_tier_for(self, endpoint, session_id=None):
        """Effective tier for `(endpoint, session_id)`: fixed host endpoints stay `host`;
        otherwise per-session override wins over the endpoint's configured tier."""
        if endpoint not in approval_model.ENDPOINTS:
            return approval_policy.HOST
        allowed = self.allowed_tiers(endpoint)
        if allowed == (approval_policy.HOST,):
            return approval_policy.HOST
        if session_id is None and _scheduled_launch.get() and approval_policy.TURBO in allowed:
            return approval_policy.TURBO
        with self._lock:
            if session_id and session_id in self._session_overrides:
                override = self._session_overrides[session_id]
                if override in allowed:
                    return override
            return self._tiers.get(endpoint, approval_policy.TURBO)

    def update(
        self,
        *,
        tiers=_UNSET,
        remote_cap=_UNSET,
        ttl_by_endpoint=_UNSET,
        configured=_UNSET,
        allow_remote_settings=_UNSET,
    ):
        """Validate and persist global permission settings. Raises ValueError on invalid input."""
        with self._lock:
            new_tiers = dict(self._tiers)
            if tiers is not _UNSET:
                if not isinstance(tiers, dict):
                    raise ValueError('tiers 必须为对象')
                for ep, chosen in tiers.items():
                    if ep not in approval_model.ENDPOINTS:
                        raise ValueError(f'未知的端标识：{ep}')
                    allowed = self.allowed_tiers(ep)
                    if not isinstance(chosen, str) or chosen not in allowed:
                        allowed_str = ' / '.join(allowed)
                        raise ValueError(f'端 {ep} 不支持权限档位 {chosen!r}（可选：{allowed_str}）')
                    new_tiers[ep] = chosen

            new_cap = self._remote_cap
            if remote_cap is not _UNSET:
                if remote_cap is not None and (not isinstance(remote_cap, str) or remote_cap not in approval_policy.CAPS):
                    raise ValueError(f'无效的远程上限：{remote_cap!r}')
                new_cap = remote_cap

            new_ttl = dict(self._ttl_by_endpoint)
            if ttl_by_endpoint is not _UNSET:
                if not isinstance(ttl_by_endpoint, dict):
                    raise ValueError('ttl_by_endpoint 必须为对象')
                for ep, raw_val in ttl_by_endpoint.items():
                    if ep not in approval_model.ENDPOINTS:
                        raise ValueError(f'未知的端标识：{ep}')
                    if raw_val is None:
                        new_ttl.pop(ep, None)
                    elif isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
                        raise ValueError(f'端 {ep} 的过期秒数必须为正数')
                    else:
                        seconds = float(raw_val)
                        if not (0 < seconds <= MAX_TTL_SECONDS):
                            raise ValueError(f'端 {ep} 的过期秒数需在 1 秒至 7 天之间')
                        new_ttl[ep] = seconds

            new_configured = self._configured
            if configured is not _UNSET:
                if not isinstance(configured, bool):
                    raise ValueError('configured 必须为布尔值')
                new_configured = configured
            elif tiers is not _UNSET:
                new_configured = True

            new_allow_remote = self._allow_remote_settings
            if allow_remote_settings is not _UNSET:
                if not isinstance(allow_remote_settings, bool):
                    raise ValueError('allow_remote_settings 必须为布尔值')
                new_allow_remote = allow_remote_settings

            self._tiers = new_tiers
            self._remote_cap = new_cap
            self._ttl_by_endpoint = new_ttl
            self._configured = new_configured
            self._allow_remote_settings = new_allow_remote
            self.revision += 1
            self._persist_locked()
            self._sync_approvals_ttl_locked()
        return self.snapshot()

    def _sync_approvals_ttl_locked(self):
        board = self._board
        approvals = getattr(board, 'approvals', None) if board is not None else None
        if isinstance(approvals, approval_store.ApprovalStore):
            approvals.ttl_by_endpoint = dict(self._ttl_by_endpoint)

    def set_session_override(self, session_id, endpoint, tier, *, is_local=True):
        """Set or clear (`tier=None`) a per-session temporary tier override.

        Raises ``ValueError`` for unsupported endpoint/tier combinations and
        ``PermissionError`` when a remote caller attempts to set a tier above
        ``remote_cap``.
        """
        if not isinstance(session_id, str) or not session_id:
            raise ValueError('无效的会话 ID')
        if endpoint not in approval_model.ENDPOINTS:
            raise ValueError(f'未知的端标识：{endpoint}')
        allowed = self.allowed_tiers(endpoint)
        readonly = allowed == (approval_policy.HOST,)

        with self._lock:
            cap = self._remote_cap
            if tier is None:
                had_override = session_id in self._session_overrides
                if not is_local and had_override and cap is not None and not readonly:
                    fallback = self._tiers.get(endpoint, approval_policy.TURBO)
                    if approval_policy.tier_rank(fallback) > approval_policy.cap_rank(cap):
                        raise PermissionError('清除临时权限档位后，该端默认档位超过远程上限')
                self._session_overrides.pop(session_id, None)
            else:
                if readonly:
                    raise ValueError(f'端 {endpoint} 固定沿用宿主权限设置，不支持修改临时档位')
                if not isinstance(tier, str) or tier not in allowed:
                    allowed_str = ' / '.join(allowed)
                    raise ValueError(f'端 {endpoint} 不支持权限档位 {tier!r}（可选：{allowed_str}）')
                if not is_local and cap is not None:
                    if approval_policy.tier_rank(tier) > approval_policy.cap_rank(cap):
                        raise PermissionError('远程设备不能将会话权限档位设置为高于远程上限')
                self._session_overrides[session_id] = tier
            self.revision += 1
            self._persist_locked()
            eff = self.effective_tier_for(endpoint, session_id)
            ov = None if readonly else self._session_overrides.get(session_id)
        return {
            'session_id': session_id,
            'endpoint': endpoint,
            'permission_tier': eff,
            'permission_override': ov,
        }

    def clear_session_override(self, session_id):
        with self._lock:
            if session_id in self._session_overrides:
                self._session_overrides.pop(session_id, None)
                self.revision += 1
                self._persist_locked()

    def snapshot(self, *, board=None):
        """Complete JSON payload for `GET /api/permissions`."""
        target_board = board if board is not None else self._board
        data_dir = self._data_dir()
        endpoints_info = {}
        recommended = {}
        with self._lock:
            configured = self._configured
            tiers_copy = {ep: self._tiers[ep] for ep in approval_model.ENDPOINTS}
            remote_cap = self._remote_cap
            ttl_map = dict(self._ttl_by_endpoint)
            allow_remote = self._allow_remote_settings
        for ep in approval_model.ENDPOINTS:
            cap = _endpoint_cap(ep, registry=self._registry, board=target_board, data_dir=data_dir)
            allowed = list(cap.get('permission_tiers') or ())
            default_tier = cap.get('default_permission_tier') or (
                approval_policy.HOST if allowed == [approval_policy.HOST] else approval_policy.ASK
            )
            recommended[ep] = default_tier
            endpoints_info[ep] = {
                'endpoint': ep,
                'host': cap.get('host'),
                'display_name': cap.get('display_name') or ep,
                'tier': tiers_copy[ep],
                'allowed_tiers': allowed,
                'default_tier': default_tier,
                'readonly': allowed == [approval_policy.HOST],
                'ttl': float(ttl_map.get(ep, approval_store.DEFAULT_TTL)),
                'notes': cap.get('notes') or '',
            }
        return {
            'configured': configured,
            'tiers': tiers_copy,
            'recommended_tiers': recommended,
            'remote_cap': remote_cap,
            'default_ttl': approval_store.DEFAULT_TTL,
            'ttl_by_endpoint': ttl_map,
            'allow_remote_settings': allow_remote,
            'endpoints': endpoints_info,
            'tier_options': [dict(item) for item in TIER_OPTIONS],
            'remote_cap_options': [dict(item) for item in REMOTE_CAP_OPTIONS],
        }


def _bump_board_events(board):
    events = getattr(board, 'events', None)
    if events is not None and isinstance(getattr(board, 'event_seq', None), int):
        try:
            with events:
                board.event_seq += 1
                events.notify_all()
        except Exception:
            pass


def _is_attachable_board(board):
    """True for real Board / HTTPServer instances, False for Mock objects in unit tests."""
    return isinstance(board, HTTPServer)


def board_permissions(board):
    """Return `board.permissions`, creating it lazily for bare test servers that bypass `Board.__init__`."""
    existing = getattr(board, 'permissions', None) if board is not None else None
    if isinstance(existing, PermissionSettings):
        return existing
    perms = PermissionSettings(paths.DATA_DIR / PERMISSIONS_FILENAME, board=board if _is_attachable_board(board) else None)
    if _is_attachable_board(board):
        board.permissions = perms
    return perms


def create_board_approvals(board, permissions=None):
    """Construct an `ApprovalStore` wired to `permissions` and `board`'s SSE condition."""
    perms = permissions if isinstance(permissions, PermissionSettings) else board_permissions(board)
    store = approval_store.ApprovalStore(
        paths.DATA_DIR / APPROVALS_FILENAME,
        ttl_by_endpoint=perms.ttl_by_endpoint(),
        policy=approval_policy.make_store_policy(
            lambda ticket: perms.effective_tier_for(ticket.get('endpoint'), ticket.get('session_id')),
            perms.remote_cap,
        ),
    )
    if _is_attachable_board(board):
        store.subscribe(lambda _event: _bump_board_events(board))
    return store


def board_approvals(board):
    """Return `board.approvals`, creating it lazily for bare test servers that bypass `Board.__init__`."""
    existing = getattr(board, 'approvals', None) if board is not None else None
    if isinstance(existing, approval_store.ApprovalStore):
        return existing
    store = create_board_approvals(board)
    if _is_attachable_board(board):
        board.approvals = store
    return store


def effective_endpoint(board, session_id, *, task=None):
    """Resolve one of the seven `ENDPOINTS` for `session_id` via `resolve_session_origin`."""
    task_snap = dict(task) if isinstance(task, dict) else None
    tpath_hint = None
    rpath_hint = None
    if board is not None:
        lock = getattr(board, 'lock', None)
        if lock is not None and hasattr(lock, '__enter__'):
            with lock:
                if task_snap is None and isinstance(getattr(board, 'sessions', None), dict):
                    row = board.sessions.get(session_id)
                    task_snap = dict(row) if isinstance(row, dict) else None
                provider = (task_snap or {}).get('provider') or 'codex'
                if provider == 'antigravity':
                    tpath_hint = (getattr(board, 'antigravity_transcripts', None) or {}).get(session_id)
                elif provider == 'claude':
                    tpath_hint = (getattr(board, 'claude_transcripts', None) or {}).get(session_id)
                elif provider == 'codex':
                    rpath_hint = (getattr(board, 'rollout_paths', None) or {}).get(session_id)
    if not task_snap:
        return 'codex_cli'
    return resolve_session_origin(task_snap, transcript_path=tpath_hint, rollout_path=rpath_hint)['endpoint']


def is_team_worker_session(session_id):
    """True for a hidden multi-agent team worker; those turns never wait for a human approval."""
    from tatai.core import teams
    try:
        return bool(teams.root_for_worker_session(session_id))
    except Exception:
        return False


@contextmanager
def scheduled_session_launch():
    """Scope first-turn permissions to this scheduler launch before a session ID exists."""
    token = _scheduled_launch.set(True)
    try:
        yield
    finally:
        _scheduled_launch.reset(token)


def is_scheduled_turn_active(board, session_id):
    """True only while the scheduler owns this session's unattended turn."""
    engine = getattr(board, 'schedule_engine', None)
    active = getattr(engine, 'is_session_scheduled_active', None)
    if not session_id or not callable(active) or active(session_id) is not True:
        return False
    with board.lock:
        return not bool((board.followups.get(session_id) or {}).get('guest_tool_policy'))


def effective_tier(board, session_id, *, task=None, endpoint=None):
    """Compute the effective permission tier for `session_id` on `board`.

    Team workers and unattended scheduled turns use Turbo on configurable endpoints.
    """
    ep = endpoint if endpoint in approval_model.ENDPOINTS else effective_endpoint(board, session_id, task=task)
    perms = board_permissions(board)
    if approval_policy.TURBO in perms.allowed_tiers(ep) and (
        is_team_worker_session(session_id) or is_scheduled_turn_active(board, session_id)
    ):
        return approval_policy.TURBO
    return perms.effective_tier_for(ep, session_id)


__all__ = [
    'is_scheduled_turn_active',
    'is_team_worker_session',
    'APPROVALS_FILENAME',
    'PERMISSIONS_FILENAME',
    'PermissionSettings',
    'REMOTE_CAP_OPTIONS',
    'TIER_OPTIONS',
    'board_approvals',
    'board_permissions',
    'create_board_approvals',
    'effective_endpoint',
    'effective_tier',
]
