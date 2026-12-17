"""Claude host adapter: CLI/App detection, verified ranges, hook status and capabilities."""
import json
from pathlib import Path
import shlex

import claude_launch
import cli_continuations

from tatai import identity, paths
from tatai.core.approvals import policy as approval_policy
from tatai.hosts.adapter import (
    HostAdapter,
    SemVer,
    VersionRange,
    build_endpoint_capabilities,
    latest_install_report,
    load_cached_models,
    parse_version,
)
from tatai.hosts.claude.state import claude_status
from tatai.hosts.claude.transcript import read_claude_transcript
from tatai.hosts.origins import resolve_session_origin

CLAUDE_EFFORTS = tuple(claude_launch.EFFORTS)

BUILTIN_CLAUDE_MODELS = (
    {'id': 'fable', 'name': 'Fable', 'efforts': list(CLAUDE_EFFORTS), 'default_effort': None},
    {'id': 'opus', 'name': 'Opus', 'efforts': list(CLAUDE_EFFORTS), 'default_effort': None},
    {'id': 'sonnet', 'name': 'Sonnet', 'efforts': list(CLAUDE_EFFORTS), 'default_effort': None},
    {'id': 'haiku', 'name': 'Haiku', 'efforts': list(CLAUDE_EFFORTS), 'default_effort': None},
)

CLAUDE_CLI_VERSION_RANGE = VersionRange(
    min_version='2.0.0',
    max_exclusive='3.0.0',
    verified_version='2.1.330',
)
CLAUDE_APP_VERSION_RANGE = VersionRange(
    min_version='1.0.0',
    max_exclusive='10.0.0',
    verified_version='6.28899.2',
)


def _desktop_bundled_claude_binaries(home):
    """Claude Desktop's bundled Claude Code binaries, newest version first."""
    base = Path(home) / 'Library' / 'Application Support' / 'Claude' / 'claude-code'
    try:
        entries = [entry for entry in base.iterdir() if entry.is_dir()]
    except OSError:
        return ()
    ranked = []
    for entry in entries:
        ver = parse_version(entry.name) or SemVer(0, 0, 0)
        ranked.append((ver, entry.name, entry / 'claude'))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return tuple((candidate, 'app_bundle') for _, _, candidate in ranked)


class ClaudeAdapter(HostAdapter):
    """Adapter covering `claude_app` (Claude Desktop Code tab) and `claude_cli`."""

    host_id = 'claude'
    display_name = 'Claude'
    endpoints = ('claude_app', 'claude_cli')
    ENDPOINT_PERMISSION_TIERS = {
        'claude_app': approval_policy.TIERS,
        'claude_cli': approval_policy.TIERS,
    }
    cli_binaries = ('claude',)
    app_bundles = ('Claude.app',)
    app_bundle_cli_relpaths = (
        'Claude.app/Contents/Resources/claude',
    )
    version_ranges = {
        'claude_app': CLAUDE_APP_VERSION_RANGE,
        'claude_cli': CLAUDE_CLI_VERSION_RANGE,
    }

    def _fallback_cli_candidates(self, *, home, applications_dirs):
        return _desktop_bundled_claude_binaries(home)

    def hook_status(self, *, data_dir=None, home=None, board=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        reg_path = data / 'claude-integration.json'
        registration = None
        try:
            raw = json.loads(reg_path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                registration = raw
        except (OSError, ValueError):
            registration = None
        enabled = bool(registration and registration.get('enabled'))
        marketplace_present = (data / 'claude-marketplace').is_dir()
        last_report = latest_install_report(data / 'claude-install-reports')
        live = claude_status(board) if board is not None else None
        session_count = live.get('sessions', 0) if isinstance(live, dict) else 0
        if enabled:
            install_status = 'installed'
        elif registration is not None and registration.get('enabled') is False:
            install_status = 'disabled'
        elif last_report and not last_report.get('ok'):
            install_status = 'error'
        else:
            install_status = 'not_installed'
        return {
            'host': self.host_id,
            'configured': enabled,
            'connected': bool(session_count > 0 or (enabled and marketplace_present)),
            'plugin_id': (registration or {}).get('plugin_id') or f'{identity.CLAUDE_PLUGIN}@{identity.CLAUDE_MARKETPLACE}',
            'plugin_version': (registration or {}).get('version'),
            'marketplace_present': marketplace_present,
            'install_status': install_status,
            'last_install': last_report,
            'sessions': session_count,
        }

    def capabilities(self, *, board=None, data_dir=None):
        data = Path(data_dir) if data_dir is not None else paths.DATA_DIR
        board_models = getattr(board, 'claude_models', None) if board is not None else None
        models, source = load_cached_models(
            board_models=board_models,
            cache_path=data / 'claude-models-cache.json',
            builtin_models=BUILTIN_CLAUDE_MODELS,
            default_efforts=CLAUDE_EFFORTS,
        )
        efforts = list(CLAUDE_EFFORTS)
        return {
            'claude_app': build_endpoint_capabilities(
                endpoint='claude_app',
                host=self.host_id,
                display_name='Claude App',
                permission_tiers=self.ENDPOINT_PERMISSION_TIERS['claude_app'],
                supports_followup=True,
                supports_new_session=False,
                supports_stop=True,
                supports_model_switch=True,
                supports_effort_switch=True,
                supports_question_card=True,
                supports_direct_app=False,
                models=models,
                efforts=efforts,
                models_source=source,
                notes='看板追问通过 claude -p 分叉续写并合并展示；看板新建的 Claude 会话归属命令行端。',
            ),
            'claude_cli': build_endpoint_capabilities(
                endpoint='claude_cli',
                host=self.host_id,
                display_name='Claude Code 命令行',
                permission_tiers=self.ENDPOINT_PERMISSION_TIERS['claude_cli'],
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
                notes='支持在已信任文件夹新建会话与通过 claude -p 追问续写。',
            ),
        }

    def classify_origin(self, task, **hints):
        row = dict(task) if isinstance(task, dict) else {}
        row['provider'] = 'claude'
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
        return f'{prefix}claude --resume {shlex.quote(target)}'

    def list_sessions(self, board):
        child_ids = cli_continuations.all_child_ids()
        with board.lock:
            return [
                dict(task)
                for sid, task in board.sessions.items()
                if task.get('provider') == 'claude' and sid not in child_ids
            ]

    def read_messages(self, board, session_id):
        return read_claude_transcript(board, session_id)
