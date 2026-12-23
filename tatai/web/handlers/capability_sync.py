"""HTTP entry points for the optional Capability Sync service."""

import json
import logging
import math
import re
from urllib.parse import parse_qs, urlsplit

from tatai.core.capability_sync import board_capability_sync
from tatai.core.capability_sync.models import SCOPES, SYNC_MODES


_CAP_PATH = '/api/capability-sync/'
_READS = {'status': 'get_status', 'devices': 'get_devices', 'assets': 'get_assets'}
_POSTS = (
    'repos/probe', 'inventory/scan', 'initialize', 'sync', 'dedup', 'skills/create',
    'quarantine/resolve', 'conflicts/resolve', 'cli/align', 'rollback', 'uninstall',
)
_LOG = logging.getLogger(__name__)
_ERRORS = {
    'unknown_quarantine': (404, '未找到待归类的 Skill'),
    'unknown_conflict': (404, '未找到同步冲突'),
    'asset_missing': (404, '未找到能力文件'),
    'missing_branch': (404, '仓库中没有该同步分支'),
    'asset_exists': (409, '同名能力已存在，请先处理差异'),
    'skill_owned_by_other_scope': (409, '同名 Skill 已归属另一仓库'),
    'choose_source': (409, '本机存在不同版本，请先选择来源'),
    'repository_binding_in_use': (409, '当前仓库已有本地副本，无法直接更改地址或分支'),
    'repo_pull_only': (409, '该仓库当前为只拉取模式，禁止从本机回写'),
    'scope_unavailable': (409, '当前电脑未启用该仓库'),
    'no_enabled_repositories': (409, '请先启用至少一个仓库'),
    'safety_gate': (409, '本次改动被同步门禁拦截'),
    'auth_error': (409, 'Git 仓库鉴权失败，请检查本机凭据和访问权限'),
    'branch_protected': (409, '同步分支受保护，请检查写入权限或选择其他分支'),
    'repository_setup_failed': (409, '仓库初始化失败，请检查仓库连接和权限'),
    'non_fast_forward': (409, '远端版本已更新，本机改动将留待下一轮发布'),
    'busy': (409, '仓库正在同步，请稍后重试'),
    'checkout_blocked': (409, '本地改动阻止了仓库更新，改动已保留'),
    'cli_reconciliation_unavailable': (409, '当前无法执行 CLI 对齐'),
    'invalid_repo_url': (400, 'Git 仓库地址无效'),
    'invalid_backup_directory': (400, '所选目录不是 Tower 去重备份'),
    'invalid_commit': (400, '提交版本无效或不属于当前同步分支'),
    'invalid_parameters': (400, '请求参数无效，请检查字段和值'),
    'invalid_json': (400, '请求正文必须是有效的 JSON 对象'),
    'body_too_large': (413, '请求正文超过允许大小'),
}
_CONFIG_FLAGS = ('enabled', 'auto_sync', 'cli_auto_align', 'global_rules_enabled')


def _object(value, fields, required=()):
    if not isinstance(value, dict) or set(value) - set(fields) or not set(required) <= value.keys():
        raise ValueError('unexpected fields')
    return value


def _text(value, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ValueError('invalid text')
    return value


def _scope(value):
    if value not in SCOPES:
        raise ValueError('invalid scope')
    return value


def _bool(data, key, default):
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ValueError('invalid boolean')
    return value


def _repo_settings(repos):
    for patch in _object(repos, SCOPES).values():
        _object(patch, ('enabled', 'url', 'branch', 'sync_mode'))
        if 'sync_mode' in patch and patch['sync_mode'] not in SYNC_MODES:
            raise ValueError('invalid capability sync mode')
        _bool(patch, 'enabled', False)
        for key in ('url', 'branch'):
            if key in patch and (not isinstance(patch[key], str) or '\0' in patch[key]):
                raise ValueError('invalid repository setting')


def _config(data):
    _object(data, (*_CONFIG_FLAGS, 'repos', 'poll_interval_sec', 'debounce_sec'))
    for key in _CONFIG_FLAGS:
        _bool(data, key, False)
    if 'repos' in data:
        _repo_settings(data['repos'])
    for key in ('poll_interval_sec', 'debounce_sec'):
        if key in data:
            value = data[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value < (
                0 if key == 'debounce_sec' else 0.05
            ):
                raise ValueError('invalid interval')
    return data


def _assignments(rows, *, scope=None):
    if not isinstance(rows, list):
        raise ValueError('invalid assignments')
    for row in rows:
        if isinstance(row, str) and scope is not None:
            _text(row)
            continue
        _object(row, ('scope', 'name', 'kind', 'source_path', 'path', 'recipe', 'segment'), ('name',))
        _scope(row.get('scope', scope))
        if scope is not None and row.get('scope', scope) != scope:
            raise ValueError('conflicting assignment')
        _text(row['name'])
        if row.get('kind', 'skill') not in ('skill', 'plugin', 'rule', 'cli'):
            raise ValueError('invalid kind')
        for key in ('source_path', 'path', 'segment'):
            if key in row:
                _text(row[key])
        if 'recipe' in row and not isinstance(row['recipe'], dict):
            raise ValueError('invalid recipe')


def _plan(data):
    _object(data, ('preview_id', 'repos', 'assignments', *SCOPES))
    if 'preview_id' in data:
        _text(data['preview_id'])
    if 'repos' in data:
        _repo_settings(data['repos'])
    for scope in SCOPES:
        if scope in data:
            _assignments(data[scope], scope=scope)
    rows = data.get('assignments', [])
    if isinstance(rows, dict):
        rows = [{'name': name, 'scope': scope} for name, scope in rows.items()]
    _assignments(rows)
    return data


def _json_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate key')
    return result


def _invalid_constant(_):
    raise ValueError('invalid JSON constant')


def _post_arguments(endpoint, data):
    if endpoint == 'repos/probe':
        _object(data, ('url', 'branch', 'scope'), ('url',))
        if 'scope' in data:
            _scope(data['scope'])
        return 'probe_repo', (_text(data['url']),), {'sync_branch': _text(data.get('branch', 'main'))}
    if endpoint == 'inventory/scan':
        _object(data, ())
        return 'init_preview', (), {}
    if endpoint == 'initialize':
        return 'init_apply', (_plan(data),), {}
    if endpoint == 'sync':
        _object(data, ('scope',))
        if 'scope' in data:
            _scope(data['scope'])
        return 'sync_now', (), {'trigger': 'manual'}
    if endpoint == 'dedup':
        _object(data, ('adopt_divergent',))
        return 'dedup_now', (), {'adopt_divergent': _bool(data, 'adopt_divergent', False)}
    if endpoint == 'skills/create':
        _object(data, ('name', 'scope', 'content', 'files'), ('name', 'scope', 'content'))
        files = data.get('files')
        if files is not None and (not isinstance(files, dict) or any(
            not name or '\0' in name or not isinstance(content, str) for name, content in files.items()
        )):
            raise ValueError('invalid attachments')
        return 'create_skill', (_text(data['name']), _scope(data['scope']), _text(data['content'])), {'files': files}
    if endpoint == 'quarantine/resolve':
        _object(data, ('name', 'action', 'scope', 'source_path', 'allow_heuristic_waiver'), ('name',))
        action = data.get('action')
        if isinstance(action, dict):
            if 'scope' in data or 'source_path' in data:
                raise ValueError('ambiguous action')
            _object(action, ('action', 'scope', 'source_path', 'allow_heuristic_waiver'))
            if 'allow_heuristic_waiver' in data:
                if 'allow_heuristic_waiver' in action:
                    raise ValueError('ambiguous waiver')
                action = {**action, 'allow_heuristic_waiver': data['allow_heuristic_waiver']}
        else:
            action = {key: data[key] for key in ('action', 'scope', 'source_path', 'allow_heuristic_waiver')
                      if key in data}
        if 'scope' in action and 'action' in action:
            raise ValueError('ambiguous action')
        if action.get('scope', action.get('action')) not in (*SCOPES, 'ignore', 'dismiss'):
            raise ValueError('invalid action')
        if 'source_path' in action:
            _text(action['source_path'])
        if 'allow_heuristic_waiver' in action:
            _bool(action, 'allow_heuristic_waiver', False)
        return 'resolve_quarantine', (_text(data['name']), action), {}
    if endpoint == 'conflicts/resolve':
        _object(data, ('scope', 'asset', 'strategy'), ('scope', 'asset', 'strategy'))
        if data['strategy'] not in ('remote', 'local', 'keep_remote', 'keep_local', 'dismiss'):
            raise ValueError('invalid strategy')
        return 'resolve_conflict', (_scope(data['scope']), _text(data['asset']), data['strategy']), {}
    if endpoint == 'cli/align':
        _object(data, ('scope', 'name', 'apply_changes'))
        if 'scope' in data:
            _scope(data['scope'])
        if 'name' in data:
            _text(data['name'])
        return 'reconcile_clis', (), {'apply_changes': _bool(data, 'apply_changes', True)}
    if endpoint == 'rollback':
        _object(data, ('scope', 'commit_sha'), ('scope', 'commit_sha'))
        sha = _text(data['commit_sha'])
        if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
            raise ValueError('invalid commit')
        return 'rollback', (_scope(data['scope']), sha), {}
    _object(data, ('restore_backup_dir', 'confirmed'))
    if not _bool(data, 'confirmed', True):
        raise ValueError('uninstall was declined')
    return 'uninstall', (), {'restore_backup_dir': _text(data.get('restore_backup_dir'), optional=True)}


class CapabilitySyncHandlers:
    def _capability_access(self, *, write=False):
        principal = self.current_principal()
        if not principal.authenticated:
            self.send_json(401, {'error': 'authentication_required', 'message': '请先登录 Tower'})
        elif principal.kind not in ('browser', 'local_tool', 'remote_device') or (
            write and not (
                principal.kind == 'remote_device' or self.from_local_browser() or self.valid_local_tool()
            )
        ):
            self.send_json(403, {'error': 'forbidden', 'message': '此操作仅限有权限的机主设备'})
        elif write and not self.valid_write_origin():
            self.send_json(403, {'error': 'invalid_origin', 'message': '请求来源校验失败'})
        else:
            return True
        return False

    def _capability_error(self, error, result=None):
        status, message = _ERRORS.get(error, (409, '操作暂未完成，请查看同步状态后重试'))
        self.send_json(status, {**(result or {}), 'ok': False, 'error': error, 'message': message})

    def _capability_result(self, result):
        if isinstance(result, dict) and result.get('ok') is False:
            # A probe diagnostic is still meaningful when Git reports missing credentials.
            nested = result.get('sync', {}).get('repos', result.get('repos', {}))
            error = result.get('error') or next(
                (item['error'] for item in nested.values() if isinstance(item, dict) and item.get('error')),
                'sync_incomplete')
            self._capability_error(error, result)
        else:
            self.send_json(200, result)

    def _capability_body(self, endpoint):
        lengths = self.headers.get_all('Content-Length', [])
        limit = (512 if endpoint in ('skills/create', 'initialize') else 64) * 1024
        if (len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,20}', lengths[0])
                or self.headers.get_all('Transfer-Encoding', [])
                or self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/json'):
            self.close_connection = True
            raise ValueError('invalid request framing')
        length = int(lengths[0])
        if length > limit:
            self.close_connection = True
            raise OverflowError('body too large')
        body = self.rfile.read(length)
        if len(body) != length:
            self.close_connection = True
            raise ValueError('truncated request')
        data = json.loads(body.decode('utf-8'), object_pairs_hook=_json_pairs, parse_constant=_invalid_constant)
        if not isinstance(data, dict):
            raise ValueError('expected JSON object')
        return data

    def get_capability_sync(self, path, _match):
        if not self._capability_access():
            return
        endpoint = path.removeprefix(_CAP_PATH)
        try:
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, strict_parsing=True,
                             max_num_fields=2)
            if set(query) - ({'scope', 'limit'} if endpoint == 'history' else set()) or any(
                len(values) != 1 for values in query.values()
            ):
                raise ValueError('unexpected query')
            scope = _scope(query['scope'][0]) if 'scope' in query else None
            limit = query.get('limit', ['20'])[0]
            if not re.fullmatch(r'[1-9][0-9]?|100', limit):
                raise ValueError('invalid limit')
        except ValueError:
            self._capability_error('invalid_parameters')
            return
        service = board_capability_sync(self.server)
        try:
            if endpoint == 'history':
                if scope is not None:
                    result = {'ok': True, 'scope': scope, 'history': service.list_history(scope, limit=int(limit))}
                else:
                    result = {'ok': True, 'history': {
                        item: service.list_history(item, limit=int(limit)) for item in SCOPES}}
            else:
                result = getattr(service, _READS[endpoint])()
            self._capability_result(result)
        except (ValueError, OSError, RuntimeError):
            _LOG.warning('Capability Sync read failed for %s', endpoint)
            self.send_json(500, {'error': 'capability_sync_unavailable', 'message': '暂时无法读取能力同步状态'})

    def write_capability_sync(self, path, _match):
        if not self._capability_access(write=True):
            return
        endpoint = path.removeprefix(_CAP_PATH)
        try:
            payload = self._capability_body(endpoint)
        except OverflowError:
            self._capability_error('body_too_large')
            return
        except (ValueError, RecursionError):
            self._capability_error('invalid_json')
            return
        try:
            if urlsplit(self.path).query:
                raise ValueError('unexpected query')
            if endpoint == 'config':
                method, args, kwargs = 'update_config', (_config(payload),), {}
            else:
                method, args, kwargs = _post_arguments(endpoint, payload)
            service = board_capability_sync(self.server)
            if endpoint in ('config', 'initialize', 'uninstall'):
                with self.server._capability_sync_lock:
                    result = getattr(service, method)(*args, **kwargs)
                    self.server.start_capability_sync()
            else:
                result = getattr(service, method)(*args, **kwargs)
            self._capability_result(result)
        except (ValueError, TypeError, OverflowError, RecursionError):
            self._capability_error('invalid_parameters')
        except (OSError, RuntimeError):
            _LOG.warning('Capability Sync write failed for %s', endpoint)
            self.send_json(500, {'error': 'capability_sync_unavailable', 'message': '能力同步暂时无法完成此操作'})


CAPABILITY_GET_ROUTES = [
    (re.compile(f'{_CAP_PATH}(?:status|devices|assets|history)').fullmatch, CapabilitySyncHandlers.get_capability_sync),
]
CAPABILITY_POST_ROUTES = [
    (re.compile(f"{_CAP_PATH}(?:{'|'.join(_POSTS)})").fullmatch, CapabilitySyncHandlers.write_capability_sync),
]
CAPABILITY_PUT_ROUTES = [
    (re.compile(f'{_CAP_PATH}config').fullmatch, CapabilitySyncHandlers.write_capability_sync),
]
