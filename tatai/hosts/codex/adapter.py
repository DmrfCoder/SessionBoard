"""Codex host adapter: CLI/App detection, verified ranges, hook status and capabilities."""
import json
import os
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
from tatai.hosts.codex.app import codex_task, relay_connected
from tatai.hosts.codex.transcript import _read_codex_transcript
from tatai.hosts.origins import resolve_session_origin

CODEX_EFFORTS = ('low', 'medium', 'high', 'xhigh')

BUILTIN_CODEX_MODELS = (
    {'id': 'gpt-5.4', 'name': 'GPT-5.4', 'efforts': list(CODEX_EFFORTS), 'default_effort': 'medium'},
    {'id': 'gpt-5.3-codex', 'name': 'GPT-5.3 Codex', 'efforts': list(CODEX_EFFORTS), 'default_effort': 'medium'},
    {'id': 'o3', 'name': 'o3', 'efforts': list(CODEX_EFFORTS), 'default_effort': 'medium'},
)

CODEX_CLI_VERSION_RANGE = VersionRange(
    min_version='0.100.0',
    max_exclusive='2.0.0',
    verified_version='0.167.0-alpha.3.2',
)
CODEX_APP_VERSION_RANGE = VersionRange(
    min_version='25.0.0',
    max_exclusive='30.0.0',
    verified_version='26.1111.71704',
)


def _installed_codex_plugin_version(home):
    """Read-only lookup of the installed session-board Codex plugin version, if any."""
    cache_dir = Path(home) / '.codex' / 'plugins' / 'cache' / identity.CODEX_MARKETPLACE / identity.CODEX_PLUGIN
    try:
        entries = sorted((p for p in cache_dir.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    except OSError:
        entries = []
    for entry in entries:
        manifest_path = entry / '.codex-plugin' / 'plugin.json'
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            if isinstance(manifest, dict) and manifest.get('name') == identity.CODEX_PLUGIN:
                return manifest.get('version') or entry.name
        except (OSError, ValueError):
            continue
    return None


def _codex_marketplace_registered(home):
    """Read-only check whether ~/.agents/plugins/marketplace.json lists our plugin."""
    market = Path(home) / '.agents' / 'plugins' / 'marketplace.json'
    try:
        data = json.loads(market.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    plugins = data.get('plugins') if isinstance(data, dict) else None
    if not isinstance(plugins, list):
        return False
    return any(isinstance(item, dict) and item.get('name') == identity.CODEX_PLUGIN for item in plugins)


class CodexAdapter(HostAdapter):
    """Adapter covering `codex_app` (ChatGPT/Codex desktop) and `codex_cli`."""

    host_id = 'codex'
    display_name = 'Codex'
    endpoints = ('codex_app', 'codex_cli')
    ENDPOINT_PERMISSION_TIERS = {
        'codex_app': approval_policy.TIERS,
        'codex_cli': approval_policy.TIERS,
    }
    cli_binaries = ('codex',)
    app_bundles = ('ChatGPT.app', 'Codex.app')
    app_bundle_cli_relpaths = (
        'ChatGPT.app/Contents/Resources/codex-cli/bin/codex',
        'Codex.app/Contents/Resources/codex-cli/bin/codex',
    )
    version_ranges = {
        'codex_app': CODEX_APP_VERSION_RANGE,
        'codex_cli': CODEX_CLI_VERSION_RANGE,
    }

    def _extra_cli_candidates(self, *, home, applications_dirs):
        resources = os.environ.get('CODEX_ELECTRON_RESOURCES_PATH')
        if resources:
            return ((Path(resources) / 'codex-cli' / 'bin' / 'codex', 'env'),)
        return ()

    def hook_status(self, *, data_dir=None, home=None, board=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        resolved_home = Path(home) if home is not None else Path.home()
        plugin_version = _installed_codex_plugin_version(resolved_home)
        marketplace_ok = _codex_marketplace_registered(resolved_home)
        configured = bool(plugin_version or marketplace_ok)
        relay_ok = relay_connected(data / 'native-relay-v2.sock')
        last_report = latest_install_report(data / 'install-reports')
        session_count = 0
        if board is not None:
            child_ids = cli_continuations.all_child_ids()
            with board.lock:
                session_count = sum(
                    1 for sid, task in board.sessions.items()
                    if codex_task(task) and sid not in child_ids
                )
        install_status = 'installed' if configured else 'not_installed'
        if last_report and not last_report.get('ok') and not configured:
            install_status = 'error'
        return {
            'host': self.host_id,
            'configured': configured,
            'connected': bool(relay_ok or session_count > 0),
            'relay_connected': relay_ok,
            'plugin_id': f'{identity.CODEX_PLUGIN}@{identity.CODEX_MARKETPLACE}',
            'plugin_version': plugin_version,
            'marketplace_registered': marketplace_ok,
            'install_status': install_status,
            'last_install': last_report,
            'sessions': session_count,
        }

    def capabilities(self, *, board=None, data_dir=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        board_models = getattr(board, 'models', None) if board is not None else None
        models, source = load_cached_models(
            board_models=board_models,
            cache_path=data / 'codex-models-cache.json',
            builtin_models=BUILTIN_CODEX_MODELS,
            default_efforts=CODEX_EFFORTS,
        )
        efforts = list(dict.fromkeys(
            effort for item in models for effort in (item.get('efforts') or ())
        )) or list(CODEX_EFFORTS)
        return {
            'codex_app': build_endpoint_capabilities(
                endpoint='codex_app',
                host=self.host_id,
                display_name='Codex App',
                permission_tiers=self.ENDPOINT_PERMISSION_TIERS['codex_app'],
                supports_followup=True,
                supports_new_session=True,
                supports_stop=True,
                supports_model_switch=True,
                supports_effort_switch=True,
                supports_question_card=True,
                supports_direct_app=False,
                models=models,
                efforts=efforts,
                models_source=source,
                notes='通过 codex app-server 原地续接，原会话被占用时自动分叉并合并。',
            ),
            'codex_cli': build_endpoint_capabilities(
                endpoint='codex_cli',
                host=self.host_id,
                display_name='Codex 命令行',
                permission_tiers=self.ENDPOINT_PERMISSION_TIERS['codex_cli'],
                supports_followup=True,
                supports_new_session=True,
                supports_stop=True,
                supports_model_switch=True,
                supports_effort_switch=True,
                supports_question_card=True,
                supports_direct_app=False,
                models=models,
                efforts=efforts,
                models_source=source,
                notes='通过 codex app-server 续接终端与看板新建会话。',
            ),
        }

    def classify_origin(self, task, **hints):
        row = dict(task) if isinstance(task, dict) else {}
        row['provider'] = 'codex'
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
        return f'{prefix}codex resume {shlex.quote(target)}'

    def list_sessions(self, board):
        child_ids = cli_continuations.all_child_ids()
        with board.lock:
            return [
                dict(task)
                for sid, task in board.sessions.items()
                if codex_task(task) and sid not in child_ids
            ]

    def read_messages(self, board, session_id):
        return _read_codex_transcript(board, session_id)
