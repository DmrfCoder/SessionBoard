"""TRAE host adapter: IDE/CLI detection, hook status and capability declaration."""
import json
from pathlib import Path

import session_hosts

from tatai import paths
from tatai.core.approvals import policy as approval_policy
from tatai.hosts.adapter import (
    HostAdapter,
    build_endpoint_capabilities,
    latest_install_report,
)
from tatai.hosts.origins import classify_trae


def _read_workspaces_list(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    workspaces = data.get('workspaces') if isinstance(data, dict) else None
    return workspaces if isinstance(workspaces, list) else []


class TraeAdapter(HostAdapter):
    """Adapter for TRAE IDE (`trae` endpoint; IDE-only, no standalone CLI turns)."""

    host_id = 'trae'
    display_name = 'TRAE'
    endpoints = ('trae',)
    cli_binaries = ('trae', 'trae-cn')
    app_bundles = ('Trae.app', 'Trae CN.app')
    app_bundle_cli_relpaths = (
        'Trae.app/Contents/Resources/app/bin/trae',
        'Trae CN.app/Contents/Resources/app/bin/trae-cn',
    )
    # Per host-matrix.md §6, TRAE has not been verified on a real host yet:
    # installed TRAE reports `unverified`, absent reports `not_installed`.
    version_ranges = {'trae': None}

    def _endpoint_detections(self, cli_info, app_info):
        primary = app_info if app_info.get('installed') else (cli_info if cli_info.get('installed') else app_info)
        return {'trae': dict(primary, endpoint='trae')}

    def hook_status(self, *, data_dir=None, home=None, board=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        resolved_home = Path(home) if home is not None else Path.home()
        hook_workspaces = _read_workspaces_list(data / 'trae-installations.json')
        native_workspaces = _read_workspaces_list(data / 'trae-native-workspaces.json')
        user_hooks_present = any(
            (resolved_home / dirname / 'hooks.json').is_file()
            for dirname in ('.trae-cn', '.trae')
        )
        last_report = latest_install_report(data / 'trae-install-reports')
        session_count = 0
        if board is not None:
            with board.lock:
                session_count = sum(
                    1 for task in board.sessions.values()
                    if task.get('provider') == 'trae'
                )
        configured = bool(hook_workspaces or native_workspaces)
        if configured:
            install_status = 'installed'
        elif last_report and not last_report.get('ok'):
            install_status = 'error'
        else:
            install_status = 'not_installed'
        return {
            'host': self.host_id,
            'configured': configured,
            'connected': bool(session_count > 0),
            'plugin_id': 'session-board-local.session-board-original-session',
            'plugin_version': None,
            'workspaces': len(hook_workspaces),
            'native_workspaces': len(native_workspaces),
            'user_hooks_present': user_hooks_present,
            'install_status': install_status,
            'last_install': last_report,
            'sessions': session_count,
        }

    def capabilities(self, *, board=None, data_dir=None):
        return {
            'trae': build_endpoint_capabilities(
                endpoint='trae',
                host=self.host_id,
                display_name='TRAE',
                permission_tiers=(approval_policy.HOST,),
                supports_followup=True,
                supports_new_session=False,
                supports_stop=False,
                supports_model_switch=False,
                supports_effort_switch=False,
                supports_question_card=False,
                supports_direct_app=True,
                models=(),
                efforts=(),
                models_source='none',
                notes='通过 IDE 钩子与原生扩展桥接在原对话内执行追问，沿用原对话权限与模型设置。',
            ),
        }

    def classify_origin(self, task, **hints):
        return classify_trae()

    def terminal_resume_command(self, task, active_id=None):
        return None

    def list_sessions(self, board):
        with board.lock:
            return [
                dict(task)
                for task in board.sessions.values()
                if task.get('provider') == 'trae'
            ]

    def read_messages(self, board, session_id):
        return session_hosts.transcript(session_id)
