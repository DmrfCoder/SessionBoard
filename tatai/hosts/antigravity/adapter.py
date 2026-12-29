"""Antigravity host adapter: CLI/App detection, verified ranges, hook/sidecar status and capabilities."""
import json
from pathlib import Path
import shlex

import cli_continuations

from tatai import identity, paths
from tatai.core.approvals import policy as approval_policy
from tatai.hosts.adapter import (
    HostAdapter,
    VersionRange,
    build_endpoint_capabilities,
    latest_install_report,
    load_cached_models,
)
from tatai.hosts.antigravity.state import (
    _antigravity_sidecar_configured,
    antigravity_sidecar,
    get_antigravity_transport_mode,
)
from tatai.hosts.antigravity.transcript import read_antigravity_transcript
from tatai.hosts.origins import resolve_session_origin

ANTIGRAVITY_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')

BUILTIN_ANTIGRAVITY_MODELS = (
    {'id': 'gemini-4-neon-xhigh', 'name': 'Gemini 4 Neon · 超高', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-4-neon-high', 'name': 'Gemini 4 Neon · 高', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-4-neon-medium', 'name': 'Gemini 4 Neon · 中', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-4-carbon-high', 'name': 'Gemini 4 Carbon · 高', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-4-carbon-medium', 'name': 'Gemini 4 Carbon · 中', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-4-argon-high', 'name': 'Gemini 4 Argon · 高', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-4-hydrogen-xhigh', 'name': 'Gemini 4 Hydrogen · 超高', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
    {'id': 'gemini-3.8-flash-high', 'name': 'Gemini 3.8 Flash · 高', 'efforts': list(ANTIGRAVITY_EFFORTS), 'default_effort': None},
)

ANTIGRAVITY_CLI_VERSION_RANGE = VersionRange(
    min_version='1.0.0',
    max_exclusive='2.0.0',
    verified_version='1.5.14',
)
ANTIGRAVITY_APP_VERSION_RANGE = VersionRange(
    min_version='2.0.0',
    max_exclusive='3.0.0',
    verified_version='2.34.0',
)


class AntigravityAdapter(HostAdapter):
    """Adapter covering `antigravity_app` (Desktop 2.0 / IDE) and `antigravity_cli` (`agy`)."""

    host_id = 'antigravity'
    display_name = 'Antigravity'
    endpoints = ('antigravity_app', 'antigravity_cli')
    ENDPOINT_PERMISSION_TIERS = {
        'antigravity_app': (approval_policy.HOST,),
        'antigravity_cli': approval_policy.TIERS,
    }
    cli_binaries = ('agy',)
    app_bundles = ('Antigravity.app',)
    app_bundle_cli_relpaths = (
        'Antigravity.app/Contents/Resources/app/bin/agy',
        'Antigravity.app/Contents/Resources/bin/agy',
        'Antigravity.app/Contents/MacOS/agy',
    )
    version_ranges = {
        'antigravity_app': ANTIGRAVITY_APP_VERSION_RANGE,
        'antigravity_cli': ANTIGRAVITY_CLI_VERSION_RANGE,
    }

    def hook_status(self, *, data_dir=None, home=None, board=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        resolved_home = Path(home) if home is not None else Path.home()
        gemini_home = resolved_home / '.gemini'
        reg_path = data / 'antigravity-integration.json'
        registration = None
        try:
            raw = json.loads(reg_path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                registration = raw
        except (OSError, ValueError):
            registration = None
        from tatai.hosts.antigravity import app as _agy_app
        plugin_enabled = bool(registration and (registration.get('enabled') or registration.get('desired_enabled')))
        plugin_dir = gemini_home / 'config' / 'plugins' / identity.ANTIGRAVITY_PLUGIN
        plugin_present = plugin_dir.is_dir()
        direct_ready = _agy_app.direct_bridge_available(gemini_home=gemini_home, home=resolved_home)
        sidecar_configured = bool(direct_ready or _antigravity_sidecar_configured(gemini_home=gemini_home))
        sidecar_connected = bool(direct_ready or (antigravity_sidecar(board).is_connected() if board is not None else False))
        transport_mode = get_antigravity_transport_mode(data_dir=data)
        last_report = latest_install_report(data / 'antigravity-install-reports')
        session_count = 0
        if board is not None:
            child_ids = cli_continuations.all_child_ids()
            with board.lock:
                session_count = sum(
                    1 for sid, task in board.sessions.items()
                    if task.get('provider') == 'antigravity' and sid not in child_ids
                )
        configured = bool(plugin_enabled or plugin_present)
        if configured:
            install_status = 'installed'
        elif registration is not None and registration.get('enabled') is False:
            install_status = 'disabled'
        elif last_report and not last_report.get('ok'):
            install_status = 'error'
        else:
            install_status = 'not_installed'
        return {
            'host': self.host_id,
            'configured': configured,
            'connected': bool(sidecar_connected or session_count > 0),
            'plugin_id': (registration or {}).get('plugin_id') or identity.ANTIGRAVITY_PLUGIN,
            'plugin_version': (registration or {}).get('version'),
            'plugin_enabled': plugin_enabled,
            'plugin_present': plugin_present,
            'sidecar_configured': sidecar_configured,
            'sidecar_connected': sidecar_connected,
            'sidecar_send_model': bool(board is not None and antigravity_sidecar(board).supports_send_model()),
            'transport_mode': transport_mode,
            'install_status': install_status,
            'last_install': last_report,
            'sessions': session_count,
        }

    def capabilities(self, *, board=None, data_dir=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        board_models = getattr(board, 'antigravity_models', None) if board is not None else None
        cli_models, cli_source = load_cached_models(
            board_models=board_models,
            cache_path=data / 'antigravity-models-cache.json',
            builtin_models=BUILTIN_ANTIGRAVITY_MODELS,
            default_efforts=ANTIGRAVITY_EFFORTS,
        )
        return {
            'antigravity_app': build_endpoint_capabilities(
                endpoint='antigravity_app',
                host=self.host_id,
                display_name='Antigravity App',
                permission_tiers=self.ENDPOINT_PERMISSION_TIERS['antigravity_app'],
                supports_followup=True,
                supports_new_session=True,
                supports_stop=True,
                supports_model_switch=False,
                supports_effort_switch=False,
                supports_question_card=True,
                supports_direct_app=True,
                models=(),
                efforts=(),
                models_source='none',
                notes='默认通过桌面 Sidecar（agentapi）直连原会话，沿用桌面端权限与模型设置；切换 CLI 通道后走 handoff 分叉续写。',
            ),
            'antigravity_cli': build_endpoint_capabilities(
                endpoint='antigravity_cli',
                host=self.host_id,
                display_name='Antigravity 命令行',
                permission_tiers=self.ENDPOINT_PERMISSION_TIERS['antigravity_cli'],
                supports_followup=True,
                supports_new_session=True,
                supports_stop=True,
                supports_model_switch=True,
                supports_effort_switch=True,
                supports_question_card=True,
                supports_direct_app=False,
                models=cli_models,
                efforts=list(ANTIGRAVITY_EFFORTS),
                models_source=cli_source,
                notes='命令行来源会话始终走 agy --conversation 原地续写，支持切换模型、思考深度与三档权限（ACP）。',
            ),
        }

    def classify_origin(self, task, **hints):
        row = dict(task) if isinstance(task, dict) else {}
        row['provider'] = 'antigravity'
        return resolve_session_origin(row, **hints)

    def terminal_resume_command(self, task, active_id=None):
        if not isinstance(task, dict):
            return None
        sid = task.get('session_id')
        fallback = task.get('native_session_id') or sid
        target = active_id or (cli_continuations.active_native_id(sid, fallback) if sid else fallback)
        if not isinstance(target, str) or not target:
            return None
        cwd = task.get('cwd')
        prefix = f'cd {shlex.quote(cwd)} && ' if isinstance(cwd, str) and cwd.strip() else ''
        return f'{prefix}agy --conversation {shlex.quote(target)}'

    def list_sessions(self, board):
        child_ids = cli_continuations.all_child_ids()
        with board.lock:
            return [
                dict(task)
                for sid, task in board.sessions.items()
                if task.get('provider') == 'antigravity' and sid not in child_ids
            ]

    def read_messages(self, board, session_id):
        return read_antigravity_transcript(board, session_id)
