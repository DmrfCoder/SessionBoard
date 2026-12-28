"""What a paired remote device may ask the local service for (specification 11.3 and 11.5).

``ROUTES`` below is the whole whitelist, as data, so a reviewer can compare it line by line with the table in the
specification. ``check_request()`` applies it; nothing outside the table is ever forwarded. Order of checks and
the status a refused request gets:

1. HEAD, unknown methods, a malformed path (characters outside ``[A-Za-z0-9._~/-]``, ``//``, ``/./``, ``/../``,
   a trailing ``/.`` or ``/..``, ``%``, ``\\``) or any (method, path) pair not in the table -> 403.
2. A route governed by a remote capability switch that is off -> 403.
3. A query string the route does not allow (any query on a route without parameters, an unknown or repeated
   parameter, a value that does not match) -> 400.
4. A body on a route without one -> 400; wrong content type -> 415; ``body_length`` over the route's limit -> 413
   (decided from the declared length, before any body byte is read).

Paths are matched exactly as received (no decoding or normalisation). Maintaining the list: change the
specification's table first, then this data, then the per-row tests in tests/test_relay_connector.py
(``WhitelistTest``); see docs/design/relay-connector.md.
"""

import re
from urllib.parse import unquote, unquote_plus

UUID = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
NUMBER = '[0-9]+'
HUMAN_INPUT_EVENT_ID = '[A-Za-z0-9_.:-]{4,128}'
POSITIVE_NUMBER = '[0-9]*[1-9][0-9]*'
HANDOFF_ID = '[A-Za-z0-9_-]{3,64}'
PRESET_ID = '[A-Za-z0-9._-]{1,64}'
EPOCH_SECONDS = '[0-9]+(?:\\.[0-9]+)?'
SCHED_ID = 'sched_[0-9a-f]{12}'
SRUN_ID = 'srun_[0-9a-f]{16}'
STAMP_PARAM = '[A-Za-z0-9._~%+:,-]{1,256}'
ATTEMPT_ID = '[0-9a-f]{16}'
SHARE_ID = '[A-Za-z0-9_-]{22}'
TICKET_ID = 'apr_[0-9a-f]{32}'
EXT_ID = '[A-Za-z0-9][A-Za-z0-9._-]{0,63}'
PANEL_LIST_PATH = '/api/extensions/panels'
PANEL_PAGE_RE = re.compile(PANEL_LIST_PATH + '/(' + EXT_ID + ')/page')
PANEL_RPC_RE = re.compile(PANEL_LIST_PATH + '/(' + EXT_ID + ')/rpc')
_APPROVAL_STATE_NAME = '(?:pending|decided|approved|denied|expired|cancelled|superseded)'
APPROVAL_STATE = _APPROVAL_STATE_NAME + '(?:(?:,|%2[Cc])' + _APPROVAL_STATE_NAME + ')*'
_SAFE_PATH = re.compile('/[A-Za-z0-9._~/-]*')
_DOT_SEGMENT = re.compile('(^|/)\\.{1,2}(/|$)')

# Body kinds.
NO_BODY = None
JSON = 'json'
IMAGE = 'image'
MEDIA = 'media'
VIDEO_TYPES = frozenset({'video/mp4', 'video/quicktime', 'video/webm', 'video/x-m4v', 'video/m4v'})
IMAGE_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/heic', 'image/heif'})

# Remote capability switches (11.5).
FOLDER_BROWSE = 'remote.allow_folder_browse'          # default on
GLOBAL_SETTINGS = 'remote.allow_global_settings'      # default off
CAPABILITY_DEFAULTS = {FOLDER_BROWSE: True, GLOBAL_SETTINGS: False}

KIB = 1024
MIB = 1024 * KIB
# Allow a full quick-links list even with non-ASCII URLs encoded as JSON surrogate pairs.
UI_PREFERENCES_MAX_BODY = 384 * KIB
PANEL_RPC_MAX_BODY = 512 * KIB


def _absolute_path(value):
    """``path=<encoded absolute path>``: percent-encoded, decoding to an absolute path without NUL or CR/LF."""
    if not re.fullmatch("[A-Za-z0-9._~!*'()%/+-]+", value) or re.search('%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote(value, errors='strict')
    return (
        decoded.startswith('/')
        and '\x00' not in decoded
        and '\r' not in decoded
        and '\n' not in decoded
        and len(decoded) <= 4096
    )


def _preview_base_path(value):
    """``base=<encoded absolute or ~/ path>``: percent-encoded base directory for preview routes without NUL or CR/LF."""
    if not re.fullmatch("[A-Za-z0-9._~!*'()%/+-]+", value) or re.search('%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote(value, errors='strict')
    return (
        (decoded.startswith('/') or decoded == '~' or decoded.startswith('~/'))
        and '\x00' not in decoded
        and '\r' not in decoded
        and '\n' not in decoded
        and len(decoded) <= 4096
    )


def _file_ref(value):
    """``path=<encoded file ref>``: percent-encoded file path or file:// URI without NUL or CR/LF."""
    if not re.fullmatch("[A-Za-z0-9._~!*'()%/+:@,-]+", value) or re.search('%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote(value, errors='strict')
    return (
        bool(decoded.strip())
        and '\x00' not in decoded
        and '\r' not in decoded
        and '\n' not in decoded
        and len(decoded) <= 4096
    )


def _search_query(value):
    if len(value) > 1000 or re.search(r'%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote_plus(value, errors='strict')
    return 0 < len(decoded.strip()) <= 200 and not any(char in decoded for char in '\x00\r\n')


def _quota_model(value):
    if len(value) > 1800 or re.search(r'%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote_plus(value, errors='strict')
    return 0 < len(decoded) <= 150 and decoded == decoded.strip() and decoded.isprintable()


def _worktree_file(value):
    """A URL-encoded repository-relative file path for Worktree diff."""
    if not re.fullmatch("[A-Za-z0-9._~!*'()%/+:@,-]+", value) or re.search('%(?![0-9A-Fa-f]{2})', value):
        return False
    decoded = unquote_plus(value, errors='strict')
    return (
        len(decoded) <= 4096
        and not any(ch in decoded for ch in '\x00\r\n\\')
        and all(part not in ('', '.', '..') for part in decoded.split('/'))
    )


class Param:
    __slots__ = ('name', 'check')

    def __init__(self, name, check):
        self.name = name
        self.check = re.compile(check).fullmatch if isinstance(check, str) else check


class Route:
    __slots__ = ('method', 'pattern', 'regex', 'params', 'body', 'max_body', 'capability', 'note')

    def __init__(self, method, pattern, params=(), body=NO_BODY, max_body=0, capability=None, note=''):
        self.method = method
        self.pattern = pattern
        self.regex = re.compile(pattern)
        self.params = {param.name: param for param in params}
        self.body = body
        self.max_body = max_body
        self.capability = capability
        self.note = note

    def __repr__(self):
        return 'Route(%s %s)' % (self.method, self.pattern)


S = '/api/sessions/' + UUID

ROUTES = (
    # Capability Sync reads and writes are for paired owner devices only, never share guests.
    Route('GET', '/api/capability-sync/status'),
    Route('GET', '/api/capability-sync/devices'),
    Route('GET', '/api/capability-sync/assets'),
    Route('GET', '/api/capability-sync/history', params=[
        Param('scope', 'company|personal'), Param('limit', '[1-9][0-9]?|100')]),
    Route('PUT', '/api/capability-sync/config', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/repos/probe', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/inventory/scan', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/initialize', body=JSON, max_body=512 * KIB),
    Route('POST', '/api/capability-sync/sync', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/dedup', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/skills/create', body=JSON, max_body=512 * KIB),
    Route('POST', '/api/capability-sync/quarantine/resolve', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/conflicts/resolve', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/cli/align', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/rollback', body=JSON, max_body=64 * KIB),
    Route('POST', '/api/capability-sync/uninstall', body=JSON, max_body=64 * KIB),
    # Extension panels and schedules are owner-only.
    Route('GET', '/api/extensions/panels', note='已安装扩展面板列表'),
    Route('GET', '/api/extensions/panels/' + EXT_ID + '/page', note='扩展面板页面载荷'),
    Route('POST', '/api/extensions/panels/' + EXT_ID + '/rpc', body=JSON, max_body=PANEL_RPC_MAX_BODY,
          note='扩展面板接口代理'),
    Route('GET', '/api/schedules', params=[Param('session_id', UUID),
          Param('status', 'active|paused|paused_error|callback_pending|completed'),
          Param('job_kind', 'schedule|async_watch'), Param('root_run_id', '[A-Za-z0-9][A-Za-z0-9_-]{0,127}')]),
    Route('GET', '/api/schedules/runs', params=[Param('limit', NUMBER)]),
    Route('GET', '/api/schedules/' + SCHED_ID, params=[
          Param('include_script', '0|1|true|false'), Param('limit', NUMBER)]),
    Route('GET', '/api/schedules/' + SCHED_ID + '/runs', params=[Param('limit', NUMBER)]),
    Route('POST', '/api/schedules', body=JSON, max_body=256 * KIB),
    Route('POST', '/api/schedules/preview', body=JSON, max_body=16 * KIB),
    Route('PUT', '/api/schedules/' + SCHED_ID, body=JSON, max_body=256 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/delete', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/pause', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/resume', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/extend', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/run-now', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/redeliver', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/' + SCHED_ID + '/transfer', body=JSON, max_body=4 * KIB),
    Route('POST', '/api/schedules/runs/' + SRUN_ID + '/cancel', body=JSON, max_body=4 * KIB),
    # ---- GET ----
    Route('GET', '/api/summary', note='轻量状态摘要'),
    Route('GET', '/api/sessions', params=[
        Param('detail', 'full|slim'),
        Param('group_id', r'[^\s\x00-\x1f\x7f]{1,128}'),
        Param('source_kind', 'manual|feishu_group|feishu_dm'),
        Param('topic_limit', NUMBER),
        Param('include_archived', '0|1|true|false'),
        Param('since_rev', r'[A-Za-z0-9._-]{1,64}'),
    ], note='会话列表'),
    Route('GET', '/api/sessions/search', params=[
        Param('q', _search_query), Param('limit', NUMBER), Param('include_archived', '0|1|true|false'),
    ], note='按消息关键字搜索会话'),
    Route('GET', '/api/events', note='事件流，不缓冲，逐块转发'),
    Route('GET', '/api/models'),
    Route('GET', '/api/projects', params=[Param('host', 'claude|antigravity')]),
    Route('GET', '/api/folders', params=[Param('path', _absolute_path)], capability=FOLDER_BROWSE,
          note='列出个人目录下的文件夹名'),
    Route('GET', '/api/usage-limits'),
    Route('GET', '/api/aiden-usage-limits', params=[Param('refresh', '1')]),
    Route('GET', '/api/quota-usage', params=[
        Param('host', 'codex|claude|antigravity'), Param('window', '5h|24h|7d'),
        Param('model', _quota_model), Param('refresh', '0|1'),
    ]),
    Route('GET', '/api/claude-usage-limits', params=[Param('refresh', '1')]),
    Route('GET', '/api/antigravity-usage-limits', params=[Param('refresh', '1')]),
    Route('GET', '/api/antigravity-transport'),
    Route('GET', '/api/antigravity-launch/' + UUID, note='新建 Antigravity 会话时轮询'),
    Route('GET', '/api/host-icons/(codex|claude|antigravity)\\.png'),
    Route('GET', '/api/permissions', note='只读权限档位与远程上限'),
    Route('GET', '/api/approvals', params=[Param('session_id', UUID), Param('state', APPROVAL_STATE)],
          note='审批票据列表'),
    Route('GET', '/api/approvals/' + TICKET_ID, note='单张审批票据详情'),
    Route('GET', S + '/human-inputs', params=[Param('after_event_id', HUMAN_INPUT_EVENT_ID), Param('limit', NUMBER)],
          note='查询服务端可信人工输入账本'),
    Route('GET', '/api/remote/pairing/requests', note='已配对设备查看待确认配对请求（11.6）'),
    Route('GET', '/api/shares', params=[Param('session_id', UUID), Param('include_inactive', '0|1|true|false')],
          note='会话分享链接列表'),
    Route('GET', '/api/feishu/status', note='飞书通道与绑定状态'),
    Route('GET', '/api/feishu/settings', note='飞书通知配置（不含密钥）'),
    Route('GET', '/api/teams/catalog', note='多 Agent 协同编队与角色模板库'),
    Route('GET', '/api/teams/effectiveness', params=[
        Param('window_days', POSITIVE_NUMBER),
        Param('split_at', EPOCH_SECONDS),
        Param('preset', PRESET_ID),
    ], note='多 Agent 编队真实运行实效对照与新能力命中率体检'),
    Route('GET', '/api/ui-preferences', note='看板界面偏好（多设备排序等）'),
    Route('GET', '/api/worktrees'),
    Route('GET', S + '/worktree/status'),
    Route('GET', S + '/settlement', params=[
        Param('delivery_job_id', r'sched_[0-9a-f]{12}'),
        Param('wait_for_deploy', '0|1|true|false'),
        Param('wait_for_watches', '0|1|true|false'),
        Param('settle_seconds', NUMBER),
    ], note='会话权威收口状态（含回合、合回、部署、回调与子守望）'),
    Route('GET', S + '/worktree/diff', params=[Param('file', _worktree_file)]),
    Route('GET', S + '/team', note='单会话完整编队配置与验收详情'),
    Route('GET', S + '/team/trace', params=[
        Param('handoff_id', HANDOFF_ID),
        Param('max_runs', POSITIVE_NUMBER),
    ], note='单会话多 Agent 执行瀑布与交接包详情'),
    Route('GET', S + '/goals', note='单会话统一目标账本详情'),
    Route('GET', S + '/messages', params=[
        Param('since', NUMBER),
        Param('rev', NUMBER),
        Param('stamp', STAMP_PARAM),
        Param('pv', NUMBER),
        Param('include_meta', '0|1|true|false'),
        Param('final_only', '0|1|true|false'),
        Param('resolve_alias', '0|1|true|false'),
        Param('tail', NUMBER),
        Param('ws', NUMBER),
        Param('max_delta', POSITIVE_NUMBER),
        Param('tail_fallback', POSITIVE_NUMBER),
        Param('before', NUMBER),
        Param('limit', POSITIVE_NUMBER),
    ]),
    Route('GET', S + '/archive-binding', note='会话绑定的外部问题档案信息'),
    Route('GET', S + '/images/' + NUMBER + '/' + NUMBER),
    Route('GET', S + '/uploads/[A-Za-z0-9_-]{24}\\.(?:jpg|png|webp|gif|mp4|mov|webm|m4v|poster\\.jpg)'),
    Route('GET', S + '/file', params=[Param('path', _file_ref), Param('base', _preview_base_path)],
          note='会话内文件预览'),
    Route('GET', S + '/file-raw',
          params=[Param('path', _file_ref), Param('base', _preview_base_path), Param('download', '1|true|yes')],
          note='会话内文件原始字节与下载'),
    Route('GET', S + '/followup'),
    Route('GET', S + '/questions'),
    Route('GET', S + '/confirmation'),
    # ---- POST ----
    Route('POST', '/api/threads', body=JSON, max_body=256 * KIB, note='新建会话'),
    Route('POST', '/api/ui-preferences', body=JSON, max_body=UI_PREFERENCES_MAX_BODY, note='同步看板界面偏好'),
    Route('POST', '/api/worktrees/preflight', body=JSON, max_body=16 * KIB),
    Route('POST', '/api/worktrees/preference', body=JSON, max_body=16 * KIB),
    Route('POST', '/api/worktrees/settings', body=JSON, max_body=1 * KIB, capability=GLOBAL_SETTINGS),
    Route('POST', S + '/worktree/merge-preview', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/merge', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/resolve-conflict', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/skip-integration', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/integrator-deploy', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/integrator-troubleshoot', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/integrator-dismiss-blocker', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/integrator-cancel-queue', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/remove', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/wait-promote', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/wait-cancel', body=JSON, max_body=16 * KIB),
    Route('POST', S + '/worktree/settings', body=JSON, max_body=1 * KIB),
    Route('POST', '/api/antigravity-transport', body=JSON, max_body=1 * KIB, capability=GLOBAL_SETTINGS,
          note='修改全局设置'),
    Route('POST', '/api/approvals', body=JSON, max_body=32 * KIB, note='创建业务授权票据'),
    Route('POST', '/api/approvals/' + TICKET_ID + '/decide', body=JSON, max_body=8 * KIB, note='审批票据决定'),
    Route('POST', '/api/approvals/' + TICKET_ID + '/sync', body=JSON, max_body=8 * KIB, note='业务票据外部终态同步'),
    Route('POST', '/api/remote/pairing/requests/' + ATTEMPT_ID + '/confirm', body=JSON, max_body=1 * KIB,
          note='已配对设备确认新设备配对（11.6）'),
    Route('POST', '/api/remote/pairing/requests/' + ATTEMPT_ID + '/reject', body=JSON, max_body=1 * KIB,
          note='已配对设备拒绝新设备配对（11.6）'),
    Route('POST', S + '/shares', body=JSON, max_body=4 * KIB, note='创建单会话分享链接'),
    Route('POST', '/api/shares/' + SHARE_ID + '/revoke', body=JSON, max_body=1 * KIB, note='撤销单会话分享链接'),
    Route('POST', '/api/feishu/bind-code', body=JSON, max_body=1 * KIB, note='生成官方机器人 6 位绑定码'),
    Route('POST', '/api/feishu/bind-target', body=JSON, max_body=4 * KIB, note='发送飞书绑定确认卡'),
    Route('POST', '/api/feishu/unbind', body=JSON, max_body=1 * KIB, note='解除飞书账号绑定'),
    Route('POST', '/api/feishu/test-token', body=JSON, max_body=8 * KIB, note='验证自建飞书凭据'),
    Route('POST', '/api/feishu/test-card', body=JSON, max_body=4 * KIB, note='发送飞书测试卡片'),
    Route('POST', '/api/feishu/reconnect', body=JSON, max_body=1 * KIB, note='重连飞书长连接'),
    Route('POST', S + '/followup', body=JSON, max_body=256 * KIB),
    Route('POST', S + '/questions', body=JSON, max_body=32 * KIB),
    Route('POST', S + '/approval', body=JSON, max_body=1 * KIB, note='本机服务自己限 256 B'),
    Route('POST', S + '/interrupt', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/confirmation/resolve', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/read', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/viewed', body=JSON, max_body=1 * KIB, note='标记未读会话已点开以消除圆点'),
    Route('POST', S + '/archive', body=JSON, max_body=1 * KIB),
    Route('POST', S + '/pin', body=JSON, max_body=1 * KIB, note='置顶或取消置顶会话'),
    Route('POST', S + '/title', body=JSON, max_body=1 * KIB, note='自定义或恢复会话标题'),
    Route('POST', S + '/topic', body=JSON, max_body=4 * KIB, note='更新会话群组与话题元数据'),
    Route('POST', S + '/team', body=JSON, max_body=256 * KIB, note='会话开启或调整多 Agent 协同编队'),
    Route('POST', S + '/goals', body=JSON, max_body=256 * KIB, note='单会话统一目标账本编辑与归档'),
    Route('POST', S + '/uploads', body=MEDIA, max_body=64 * MIB),
    Route('POST', '/api/drafts/' + UUID + '/uploads', body=MEDIA, max_body=64 * MIB),
    # ---- PUT ----
    Route('PUT', '/api/permissions', body=JSON, max_body=16 * KIB, capability=GLOBAL_SETTINGS,
          note='修改全局权限档位与远程上限（受 remote.allow_global_settings 门控）'),
    Route('PUT', '/api/feishu/settings', body=JSON, max_body=16 * KIB, note='保存飞书通知配置'),
    Route('PUT', '/api/teams/catalog', body=JSON, max_body=256 * KIB, note='保存多 Agent 协同编队与角色模板库'),
    Route('PUT', S + '/confirmation', body=JSON, max_body=1 * KIB),
    Route('PUT', S + '/permission', body=JSON, max_body=1 * KIB, note='会话级权限档位覆盖'),
    Route('PUT', S + '/topic', body=JSON, max_body=4 * KIB, note='更新会话群组与话题元数据'),
)


class Decision:
    __slots__ = ('allowed', 'status', 'reason', 'route')

    def __init__(self, allowed, status, reason, route=None):
        self.allowed = allowed
        self.status = status
        self.reason = reason       # short English tag for tests and logs (never the path)
        self.route = route

    def __repr__(self):
        return 'Decision(%r, %r, %r)' % (self.allowed, self.status, self.reason)


def _deny(status, reason, route=None):
    return Decision(False, status, reason, route)


def safe_path(path):
    """The path part (before '?') obeys 11.3's character and segment rules."""
    return (bool(_SAFE_PATH.fullmatch(path)) and '//' not in path and not _DOT_SEGMENT.search(path))


def find_route(method, path, routes=ROUTES):
    for route in routes:
        if route.method == method and route.regex.fullmatch(path):
            return route
    return None


def _query_ok(route, query):
    if query is None:
        return True
    if not route.params or query == '':
        return False
    seen = set()
    for part in query.split('&'):
        name, sep, value = part.partition('=')
        param = route.params.get(name)
        if not sep or param is None or name in seen or not value:
            return False
        seen.add(name)
        try:
            if not param.check(value):
                return False
        except (ValueError, UnicodeDecodeError):
            return False
    return True


_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")


def _parse_headers(headers):
    """Validate request headers: no duplicates, no CR/LF/NUL/non-printable ASCII (defense in depth)."""
    parsed = {}
    for pair in (headers or ()):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            return None
        name, value = pair
        if not isinstance(name, str) or not isinstance(value, str):
            return None
        if not _HEADER_NAME.fullmatch(name) or len(name) > 64 or len(value) > 512:
            return None
        if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
            return None
        key = name.lower()
        if key in parsed:
            return None
        parsed[key] = value
    return parsed


def media_type(value):
    return (value or '').split(';', 1)[0].strip().lower()


def check_request(method, target, headers, body_length, capabilities, routes=ROUTES):
    """Decide whether to forward. ``target`` is the path with its query; ``headers`` the protocol request headers
    (lower-case pairs); ``capabilities`` maps the two switch names to booleans (missing = default)."""
    path, sep, query = target.partition('?')
    query = query if sep else None
    if method not in ('GET', 'POST', 'PUT'):
        return _deny(403, 'method')
    if not safe_path(path):
        return _deny(403, 'path')
    route = find_route(method, path, routes)
    if route is None:
        return _deny(403, 'not_allowed')
    if route.capability is not None:
        enabled = capabilities.get(route.capability, CAPABILITY_DEFAULTS[route.capability])
        if not enabled:
            return _deny(403, 'capability', route)
    if not _query_ok(route, query):
        return _deny(400, 'query', route)
    parsed_headers = _parse_headers(headers)
    if parsed_headers is None:
        return _deny(400, 'headers', route)
    if route.body is NO_BODY:
        if body_length:
            return _deny(400, 'body', route)
        return Decision(True, 0, 'ok', route)
    content_type = media_type(parsed_headers.get('content-type'))
    if route.body == JSON and content_type != 'application/json':
        return _deny(415, 'content_type', route)
    if route.body == IMAGE and content_type not in IMAGE_TYPES:
        return _deny(415, 'content_type', route)
    max_body = route.max_body
    if route.body == MEDIA:
        if content_type in IMAGE_TYPES:
            max_body = 8 * MIB
        elif content_type in VIDEO_TYPES:
            max_body = 64 * MIB
        else:
            return _deny(415, 'content_type', route)
    if body_length > max_body:
        return _deny(413, 'too_large', route)
    return Decision(True, 0, 'ok', route)


def share_routes_for(session_id, mode):
    """Build the strict single-session route table for a share guest bound to ``session_id``."""
    sid = re.escape(str(session_id or '').lower())
    prefix = '/api/sessions/' + sid
    allowed = [
        Route('GET', '/api/share/session', note='访客获取单个分享会话元数据'),
        Route('GET', '/api/events', note='事件流心跳唤醒'),
        Route('GET', '/api/host-icons/(codex|claude|antigravity)\\.png'),
        Route('GET', prefix + '/messages', params=[
            Param('since', NUMBER), Param('rev', NUMBER), Param('stamp', STAMP_PARAM),
            Param('pv', NUMBER), Param('tail', NUMBER), Param('ws', NUMBER),
            Param('max_delta', POSITIVE_NUMBER), Param('tail_fallback', POSITIVE_NUMBER),
            Param('before', NUMBER), Param('limit', POSITIVE_NUMBER),
        ]),
        Route('GET', prefix + '/followup'),
        Route('GET', prefix + '/questions'),
        Route('GET', prefix + '/images/' + NUMBER + '/' + NUMBER),
        Route('GET', prefix + '/uploads/[A-Za-z0-9_-]{24}\\.(?:jpg|png|webp|gif|mp4|mov|webm|m4v|poster\\.jpg)'),
    ]
    if mode == 'chat':
        allowed.extend([
            Route('POST', prefix + '/followup', body=JSON, max_body=256 * KIB),
            Route('POST', prefix + '/uploads', body=MEDIA, max_body=64 * MIB),
            Route('POST', prefix + '/questions', body=JSON, max_body=32 * KIB),
        ])
    return tuple(allowed)


def check_share_request(method, target, headers, body_length, share_scope):
    """Enforce single-session hard isolation on a share-guest connection."""
    if share_scope is None or not getattr(share_scope, 'session_id', None):
        return _deny(403, 'share_scope_missing')
    if method not in ('GET', 'POST'):
        return _deny(403, 'method')
    return check_request(
        method,
        target,
        headers,
        body_length,
        {},
        routes=share_routes_for(share_scope.session_id, share_scope.mode),
    )
