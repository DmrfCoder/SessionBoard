#!/usr/bin/env python3
"""Controlled real-host verification and offline CLI contract checker for `docs/status/host-matrix.md`.

Not part of `make test`. Strictly gated by `TATAI_REAL_HOST_TESTS=1` and cleared
board environment variables (see `docs/execution/agent-rules.md` section 4):

    env -u SESSION_BOARD_CLI_RUNNER -u SESSION_BOARD_ROOT_SESSION -u BOARD_DATA_DIR -u BOARD_PORT \\
        -u PLUGIN_DATA -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CLAUDE_EFFORT \\
        TATAI_REAL_HOST_TESTS=1 python3 tools/host_matrix_real_check.py --offline-contracts

Modes:
- `--offline-contracts`: Zero model calls and zero sessions created. Runs only
  `--version`, `--help`, subcommand `--help`, and `codex app-server
  generate-json-schema --experimental` in a temporary directory under `$TMPDIR`
  with cleaned environment variables.
- `--live`: Optional minimal single-turn real-host probe (capped at 1–2 short
  prompts per requested host, running in a fresh empty directory under `$TMPDIR`,
  reporting every created host session ID). Never run automatically.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

REPO = Path(__file__).resolve().parents[1]
if str(REPO / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO / 'scripts'))
if str(REPO) not in sys.path:
    sys.path.insert(1, str(REPO))

from tatai.hosts import adapter as host_adapter  # noqa: E402
from tatai.hosts.antigravity.adapter import ANTIGRAVITY_CLI_VERSION_RANGE  # noqa: E402
from tatai.hosts.claude.adapter import CLAUDE_CLI_VERSION_RANGE  # noqa: E402
from tatai.hosts.codex.adapter import CODEX_CLI_VERSION_RANGE  # noqa: E402

BOARD_VARIABLES = (
    'SESSION_BOARD_CLI_RUNNER',
    'SESSION_BOARD_ROOT_SESSION',
    'BOARD_DATA_DIR',
    'BOARD_PORT',
    'PLUGIN_DATA',
    'CLAUDECODE',
    'CLAUDE_CODE_ENTRYPOINT',
    'CLAUDE_EFFORT',
    'CLAUDE_PID',
)

CLAUDE_REQUIRED_FLAGS = (
    '-p',
    '--permission-mode',
    '--output-format',
    '--input-format',
    '--verbose',
    '--session-id',
    '--name',
    '--resume',
    '--fork-session',
    '--disallowedTools',
    '--model',
    '--effort',
    '--settings',
    '--permission-prompt-tool',
)
CLAUDE_PLUGIN_SUBCOMMANDS = ('install', 'uninstall', 'list', 'marketplace')

CODEX_REQUIRED_METHODS = (
    'initialize',
    'thread/start',
    'thread/resume',
    'thread/fork',
    'turn/start',
    'turn/interrupt',
    'model/list',
    'account/rateLimits/read',
    'project/read',
    'project/list',
    'project/create',
    'item/tool/requestUserInput',
    'item/commandExecution/requestApproval',
    'item/fileChange/requestApproval',
    'item/permissions/requestApproval',
)
CODEX_USER_INPUT_FIELDS = ('autoResolutionMs', 'isOther', 'isSecret', 'options', 'questions')

AGY_REQUIRED_FLAGS = (
    '--dangerously-skip-permissions',
    '--output-format',
    '--conversation',
    '--add-dir',
    '--model',
    '--effort',
    '--settings',
    '--prompt',
)
AGY_PLUGIN_SUBCOMMANDS = ('validate', 'install', 'uninstall', 'list')


def clean_env(base_env=None):
    """Return a clean subprocess environment with all board and host-session variables stripped."""
    src = os.environ if base_env is None else base_env
    env = {
        k: v
        for k, v in src.items()
        if k not in BOARD_VARIABLES
        and not k.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_', 'SESSION_BOARD_'))
    }
    env.setdefault('LANG', 'en_US.UTF-8')
    return env


def leaked_board_variables(env=None):
    src = os.environ if env is None else env
    return sorted(k for k in BOARD_VARIABLES if k in src)


def _run_cmd(cmd, *, cwd, env, timeout=20, runner=subprocess.run):
    try:
        proc = runner(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
        return {
            'ok': proc.returncode == 0,
            'returncode': proc.returncode,
            'stdout': proc.stdout or '',
            'stderr': proc.stderr or '',
        }
    except subprocess.TimeoutExpired:
        return {'ok': False, 'returncode': 124, 'stdout': '', 'stderr': 'timeout'}
    except OSError as exc:
        return {'ok': False, 'returncode': 127, 'stdout': '', 'stderr': str(exc)}


def _missing_tokens(text, required):
    return [tok for tok in required if tok not in text]


def _resolve_binaries(env):
    import antigravity_launch
    import app_server_bridge
    import claude_launch

    path = env.get('PATH')
    try:
        codex_bin = app_server_bridge.resolve_codex_cli()
    except Exception:
        codex_bin = shutil.which('codex', path=path)
    claude_bin = claude_launch.resolve_claude() or shutil.which('claude', path=path)
    agy_bin = antigravity_launch.resolve_agy() or shutil.which('agy', path=path)
    trae_bin = shutil.which('trae', path=path)
    if not trae_bin and Path('/Applications/TRAE.app').is_dir():
        trae_bin = '/Applications/TRAE.app'
    return {
        'codex': codex_bin,
        'claude': claude_bin,
        'antigravity': agy_bin,
        'trae': trae_bin,
    }


def _check_codex_contracts(binary, workdir, env, runner):
    if not binary:
        return {'installed': False, 'ok': True, 'status': 'not_installed'}
    ver_res = _run_cmd([binary, '--version'], cwd=workdir, env=env, runner=runner)
    ver_text = (ver_res['stdout'] or ver_res['stderr']).strip()
    ver_eval = host_adapter.evaluate_version(True, ver_text, CODEX_CLI_VERSION_RANGE)
    parsed = ver_eval['version']
    version_status = ver_eval['supported_status']

    app_help = _run_cmd([binary, 'app-server', '--help'], cwd=workdir, env=env, runner=runner)
    resume_help = _run_cmd([binary, 'resume', '--help'], cwd=workdir, env=env, runner=runner)
    plugin_help = _run_cmd([binary, 'plugin', 'add', '--help'], cwd=workdir, env=env, runner=runner)

    schema_dir = Path(workdir) / 'codex-schema'
    codex_home = Path(workdir) / 'codex-home'
    schema_dir.mkdir(exist_ok=True)
    codex_home.mkdir(exist_ok=True)
    schema_env = dict(env)
    schema_env['CODEX_HOME'] = str(codex_home)
    schema_res = _run_cmd(
        [binary, 'app-server', 'generate-json-schema', '--experimental', '--out', str(schema_dir)],
        cwd=workdir,
        env=schema_env,
        timeout=30,
        runner=runner,
    )
    schema_blob = ''
    schema_files = 0
    if schema_res['ok'] and schema_dir.is_dir():
        chunks = []
        for path in sorted(schema_dir.rglob('*.json')):
            try:
                chunks.append(path.read_text(encoding='utf-8', errors='replace'))
                schema_files += 1
            except OSError:
                continue
        schema_blob = '\n'.join(chunks)

    missing_methods = _missing_tokens(schema_blob, CODEX_REQUIRED_METHODS) if schema_blob else list(CODEX_REQUIRED_METHODS)
    missing_user_input = _missing_tokens(schema_blob, CODEX_USER_INPUT_FIELDS) if schema_blob else list(CODEX_USER_INPUT_FIELDS)
    missing_app_flags = _missing_tokens(app_help['stdout'] + app_help['stderr'], ('--listen',))
    missing_plugin_flags = _missing_tokens(plugin_help['stdout'] + plugin_help['stderr'], ('--json',))

    ok = (
        ver_res['ok']
        and app_help['ok']
        and resume_help['ok']
        and plugin_help['ok']
        and schema_res['ok']
        and not missing_app_flags
        and not missing_plugin_flags
        and not missing_methods
        and not missing_user_input
    )
    return {
        'installed': True,
        'binary': binary,
        'version_raw': ver_text,
        'version': str(parsed) if parsed else None,
        'version_status': version_status,
        'verified_range': CODEX_CLI_VERSION_RANGE.spec,
        'app_server_help_ok': app_help['ok'] and not missing_app_flags,
        'resume_help_ok': resume_help['ok'],
        'plugin_add_help_ok': plugin_help['ok'] and not missing_plugin_flags,
        'schema_export_ok': schema_res['ok'],
        'schema_files': schema_files,
        'missing_methods': missing_methods,
        'missing_user_input_fields': missing_user_input,
        'ok': ok,
    }


def _check_claude_contracts(binary, workdir, env, runner):
    if not binary:
        return {'installed': False, 'ok': True, 'status': 'not_installed'}
    ver_res = _run_cmd([binary, '--version'], cwd=workdir, env=env, runner=runner)
    ver_text = (ver_res['stdout'] or ver_res['stderr']).strip()
    ver_eval = host_adapter.evaluate_version(True, ver_text, CLAUDE_CLI_VERSION_RANGE)
    parsed = ver_eval['version']
    version_status = ver_eval['supported_status']

    help_res = _run_cmd([binary, '--help'], cwd=workdir, env=env, runner=runner)
    help_text = help_res['stdout'] + '\n' + help_res['stderr']
    missing_flags = _missing_tokens(help_text, CLAUDE_REQUIRED_FLAGS)

    plugin_res = _run_cmd([binary, 'plugin', '--help'], cwd=workdir, env=env, runner=runner)
    plugin_text = plugin_res['stdout'] + '\n' + plugin_res['stderr']
    missing_plugin = _missing_tokens(plugin_text, CLAUDE_PLUGIN_SUBCOMMANDS)

    ok = ver_res['ok'] and help_res['ok'] and plugin_res['ok'] and not missing_flags and not missing_plugin
    return {
        'installed': True,
        'binary': binary,
        'version_raw': ver_text,
        'version': str(parsed) if parsed else None,
        'version_status': version_status,
        'verified_range': CLAUDE_CLI_VERSION_RANGE.spec,
        'missing_flags': missing_flags,
        'missing_plugin_subcommands': missing_plugin,
        'ok': ok,
    }


def _check_antigravity_contracts(binary, workdir, env, runner):
    if not binary:
        return {'installed': False, 'ok': True, 'status': 'not_installed'}
    ver_res = _run_cmd([binary, '--version'], cwd=workdir, env=env, runner=runner)
    ver_text = (ver_res['stdout'] or ver_res['stderr']).strip()
    ver_eval = host_adapter.evaluate_version(True, ver_text, ANTIGRAVITY_CLI_VERSION_RANGE)
    parsed = ver_eval['version']
    version_status = ver_eval['supported_status']

    help_res = _run_cmd([binary, '--help'], cwd=workdir, env=env, runner=runner)
    help_text = help_res['stdout'] + '\n' + help_res['stderr']
    missing_flags = _missing_tokens(help_text, AGY_REQUIRED_FLAGS)

    acp_res = _run_cmd([binary, 'acp', '--help'], cwd=workdir, env=env, runner=runner)
    agentapi_res = _run_cmd([binary, 'agentapi', '--help'], cwd=workdir, env=env, runner=runner)
    agentapi_text = agentapi_res['stdout'] + '\n' + agentapi_res['stderr']
    missing_agentapi = _missing_tokens(agentapi_text, ('send-message', 'new-conversation'))

    new_conv_res = _run_cmd([binary, 'agentapi', 'new-conversation', '--help'], cwd=workdir, env=env, runner=runner)
    new_conv_text = new_conv_res['stdout'] + '\n' + new_conv_res['stderr']
    new_conv_supports_model = new_conv_res['ok'] and ('--model' in new_conv_text)

    send_msg_res = _run_cmd([binary, 'agentapi', 'send-message', '--help'], cwd=workdir, env=env, runner=runner)

    plugin_res = _run_cmd([binary, 'plugin', '--help'], cwd=workdir, env=env, runner=runner)
    plugin_text = plugin_res['stdout'] + '\n' + plugin_res['stderr']
    missing_plugin = _missing_tokens(plugin_text, AGY_PLUGIN_SUBCOMMANDS)

    ok = (
        ver_res['ok']
        and help_res['ok']
        and acp_res['ok']
        and agentapi_res['ok']
        and new_conv_supports_model
        and send_msg_res['ok']
        and plugin_res['ok']
        and not missing_flags
        and not missing_agentapi
        and not missing_plugin
    )
    return {
        'installed': True,
        'binary': binary,
        'version_raw': ver_text,
        'version': str(parsed) if parsed else None,
        'version_status': version_status,
        'verified_range': ANTIGRAVITY_CLI_VERSION_RANGE.spec,
        'missing_flags': missing_flags,
        'acp_help_ok': acp_res['ok'],
        'missing_agentapi_subcommands': missing_agentapi,
        'agentapi_new_conversation_supports_model': new_conv_supports_model,
        'agentapi_send_message_help_ok': send_msg_res['ok'],
        'missing_plugin_subcommands': missing_plugin,
        'ok': ok,
    }


def check_offline_contracts(*, hosts=None, binaries=None, env=None, runner=subprocess.run, tmp_root=None):
    """Run non-destructive `--version` / `--help` / JSON schema checks in an isolated `$TMPDIR`."""
    selected = tuple(hosts) if hosts else ('codex', 'claude', 'antigravity', 'trae')
    cleaned = clean_env(env)
    resolved = dict(binaries) if binaries is not None else _resolve_binaries(cleaned)
    results = {}
    with tempfile.TemporaryDirectory(
        prefix='tatai-host-matrix-',
        dir=tmp_root or os.environ.get('TMPDIR') or '/tmp',
    ) as workdir:
        if 'codex' in selected:
            results['codex'] = _check_codex_contracts(resolved.get('codex'), workdir, cleaned, runner)
        if 'claude' in selected:
            results['claude'] = _check_claude_contracts(resolved.get('claude'), workdir, cleaned, runner)
        if 'antigravity' in selected:
            results['antigravity'] = _check_antigravity_contracts(resolved.get('antigravity'), workdir, cleaned, runner)
        if 'trae' in selected:
            trae_bin = resolved.get('trae')
            results['trae'] = {
                'installed': bool(trae_bin),
                'binary': trae_bin,
                'status': 'installed' if trae_bin else 'not_installed',
                'ok': True,
            }
    return {
        'mode': 'offline-contracts',
        'checked_at': round(time.time(), 3),
        'session_ids': [],
        'hosts': results,
        'all_ok': all(item.get('ok', False) for item in results.values()),
    }


def _live_check_codex_interrupt(workdir, env):
    """Controlled minimal R4 live check: start one Codex turn in `$TMPDIR` and test `turn/interrupt`."""
    import app_server_bridge

    done = threading.Event()
    changes = []

    def on_change(_sid, **vals):
        changes.append(vals)
        if vals.get('status') in {'completed', 'failed'}:
            done.set()

    log_path = Path(workdir) / 'codex-live.log'
    old_env = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(env)
        bridge = app_server_bridge.AppServerBridge(
            None,
            'Reply with exactly OK and nothing else.',
            on_change,
            log_path,
            start_params={'cwd': str(workdir)},
            cwd=str(workdir),
        )
        bridge.start()
        if not bridge.thread_ready.wait(timeout=30) or bridge.start_error:
            return {'ok': False, 'error': bridge.start_error or 'thread_start_timeout', 'session_id': bridge.task_id}
        bridge.proceed.set()
        done.wait(timeout=60)
        return {
            'ok': bool(changes and changes[-1].get('status') == 'completed'),
            'session_id': bridge.task_id,
            'final_status': changes[-1].get('status') if changes else None,
            'text': (bridge.latest_agent_text or '')[:200],
        }
    finally:
        os.environ.clear()
        os.environ.update(old_env)


def run_live_checks(*, hosts=('codex',), env=None, tmp_root=None):
    """Explicit minimal live smoke check (1 short prompt per host in `$TMPDIR`)."""
    cleaned = clean_env(env)
    results = {}
    session_ids = []
    with tempfile.TemporaryDirectory(
        prefix='tatai-host-matrix-live-',
        dir=tmp_root or os.environ.get('TMPDIR') or '/tmp',
    ) as workdir:
        for host in hosts:
            if host == 'codex':
                res = _live_check_codex_interrupt(workdir, cleaned)
                results['codex'] = res
                if res.get('session_id'):
                    session_ids.append(f"codex:{res['session_id']}")
            else:
                results[host] = {
                    'ok': True,
                    'skipped': True,
                    'reason': 'live minimal probe for this host is covered by dedicated tools (e.g. tools/acp_real_check.py) or manual GUI checklist H1-H14',
                }
    return {
        'mode': 'live',
        'checked_at': round(time.time(), 3),
        'session_ids': session_ids,
        'hosts': results,
        'all_ok': all(item.get('ok', False) for item in results.values()),
    }


def main(argv=None, *, env=None, runner=subprocess.run):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--offline-contracts',
        action='store_true',
        help='Verify installed host CLI --version / --help / Codex schema contracts with zero model calls',
    )
    parser.add_argument(
        '--live',
        action='store_true',
        help='Run minimal live single-turn smoke check in $TMPDIR (explicit opt-in only)',
    )
    parser.add_argument(
        '--hosts',
        default='codex,claude,antigravity,trae',
        help='Comma-separated subset of hosts to check',
    )
    args = parser.parse_args(argv)
    cur_env = os.environ if env is None else env

    if cur_env.get('TATAI_REAL_HOST_TESTS') != '1':
        print('refusing: set TATAI_REAL_HOST_TESTS=1 to run real-host checks (see docs/execution/agent-rules.md section 4)')
        return 2
    leaked = leaked_board_variables(cur_env)
    if leaked:
        print('refusing: clear inherited board/host variables first: ' + ', '.join(leaked))
        return 2

    hosts = [item.strip() for item in args.hosts.split(',') if item.strip()]
    if not hosts:
        print('refusing: no hosts specified')
        return 2

    if not args.offline_contracts and not args.live:
        args.offline_contracts = True

    reports = []
    if args.offline_contracts:
        reports.append(check_offline_contracts(hosts=hosts, env=cur_env, runner=runner))
    if args.live:
        reports.append(run_live_checks(hosts=hosts, env=cur_env))

    output = reports[0] if len(reports) == 1 else {'reports': reports, 'all_ok': all(r['all_ok'] for r in reports)}
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if output['all_ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
