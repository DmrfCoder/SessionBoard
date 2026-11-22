#!/usr/bin/env python3
"""Weekly real-host compatibility smoke & offline contract verifier for Tatai v1.0 (M5-2).

Modes:
  1. Offline contract verification (safe in CI and isolated harness, never spawns real hosts):
       python3 tools/weekly_host_smoke.py --check-contracts

  2. Real-host binary version & CLI flag probe (gated behind TATAI_REAL_HOST_TESTS=1):
       TATAI_REAL_HOST_TESTS=1 python3 tools/weekly_host_smoke.py

  3. Optional single-turn read-only live smoke (requires TATAI_REAL_HOST_TESTS=1 --live-minimal):
       TATAI_REAL_HOST_TESTS=1 python3 tools/weekly_host_smoke.py --live-minimal --hosts claude

All real-host subprocesses execute in a fresh directory under $TMPDIR with board/host
environment variables stripped so they never interfere with ~/.codex/session-board-ui
or any active desktop session.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO / 'scripts'))

from tatai.core.approvals.model import ENDPOINTS  # noqa: E402
from tatai.hosts.adapter import STATUS_NOT_INSTALLED, STATUS_SUPPORTED, STATUS_UNVERIFIED  # noqa: E402
from tatai.hosts.registry import HostRegistry  # noqa: E402

REPLAY_DIR = REPO / 'tests' / 'fixtures' / 'replay'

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
    'TATAI_TEST_GUARD_LOG',
    'TATAI_HOST_PROBE',
)

CLEAN_DROP_PREFIXES = ('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_', 'SESSION_BOARD_')

# Required synthetic fixture files across all 4 host families (7 endpoints).
REQUIRED_FIXTURES = (
    'codex/app_rollout.jsonl',
    'codex/cli_rollout.jsonl',
    'codex/fork_child_rollout.jsonl',
    'codex/app_server_events.jsonl',
    'claude/app_desktop_meta.json',
    'claude/app_transcript.jsonl',
    'claude/cli_transcript.jsonl',
    'claude/sdk_cli_transcript.jsonl',
    'claude/fork_child_transcript.jsonl',
    'claude/stdio_control_frames.jsonl',
    'antigravity/desktop_transcript_full.jsonl',
    'antigravity/ide_transcript_full.jsonl',
    'antigravity/cli_transcript_full.jsonl',
    'antigravity/cli_handoff_child.jsonl',
    'antigravity/hooks_protojson.jsonl',
    'antigravity/acp_session_frames.jsonl',
    'trae/hooks_sequence.jsonl',
    'trae/native_transcript_recovery.json',
)

# Sanitization guards: fixtures must never leak local user directories or private keys.
FORBIDDEN_FIXTURE_PATTERNS = (
    re.compile(r'/Users/[A-Za-z0-9._-]+/'),
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
    re.compile(r'\bsk-ant-[A-Za-z0-9_-]{10,}'),
    re.compile(r'\bsk-[A-Za-z0-9]{20,}'),
)

# CLI help-flag checks executed when TATAI_REAL_HOST_TESTS=1 and the CLI binary is present.
CLI_HELP_CHECKS = {
    'codex_cli': (
        {
            'name': 'app-server',
            'args': ['app-server', '--help'],
            'required_tokens': ('app-server',),
            'optional_tokens': ('--listen', 'stdio'),
        },
        {
            'name': 'exec',
            'args': ['exec', '--help'],
            'required_tokens': ('--json',),
            'optional_tokens': ('--dangerously-bypass-approvals-and-sandbox', '--full-auto'),
        },
    ),
    'claude_cli': (
        {
            'name': 'root-help',
            'args': ['--help'],
            'required_tokens': (
                '--permission-prompt-tool',
                '--input-format',
                '--output-format',
                '--fork-session',
                '--resume',
            ),
            'optional_tokens': ('--dangerously-skip-permissions', '--model'),
        },
    ),
    'antigravity_cli': (
        {
            'name': 'root-help',
            'args': ['--help'],
            'required_tokens': ('acp',),
            'optional_tokens': ('agentapi', '--prompt', '-p'),
        },
        {
            'name': 'acp-help',
            'args': ['acp', '--help'],
            'required_tokens': ('acp',),
            'optional_tokens': ('--dangerously-skip-permissions',),
        },
    ),
}


def clean_env():
    """Return a sanitized environment free of board/host session variables."""
    env = {
        k: v for k, v in os.environ.items()
        if k not in BOARD_VARIABLES and not k.startswith(CLEAN_DROP_PREFIXES)
    }
    env.setdefault('LANG', 'en_US.UTF-8')
    env.setdefault('NO_COLOR', '1')
    return env


def check_contracts(replay_dir=REPLAY_DIR):
    """Offline contract verification: host registry, version ranges, capabilities, and fixtures."""
    replay_root = Path(replay_dir)
    registry = HostRegistry()
    errors = []

    endpoints_report = {}
    all_caps = registry.all_capabilities()
    for ep in ENDPOINTS:
        adapter = registry.for_endpoint(ep)
        vr = adapter.version_ranges.get(ep)
        cap = all_caps.get(ep)
        if not isinstance(cap, dict):
            errors.append(f'missing capabilities dict for endpoint {ep}')
        if ep != 'trae' and vr is None:
            errors.append(f'missing verified version range for endpoint {ep}')
        endpoints_report[ep] = {
            'host': adapter.host_id,
            'verified_range': vr.spec if vr else None,
            'verified_version': vr.verified_version if vr else None,
            'capabilities_present': isinstance(cap, dict),
        }

    fixtures_report = {}
    for rel in REQUIRED_FIXTURES:
        path = replay_root / rel
        if not path.is_file():
            errors.append(f'missing replay fixture: {rel}')
            fixtures_report[rel] = {'exists': False, 'valid': False}
            continue
        text = path.read_text(encoding='utf-8')
        leaked = [pat.pattern for pat in FORBIDDEN_FIXTURE_PATTERNS if pat.search(text)]
        if leaked:
            errors.append(f'fixture {rel} matched forbidden sanitization pattern: {leaked}')
        record_count = 0
        parse_ok = True
        try:
            if path.suffix == '.jsonl':
                for idx, line in enumerate(text.splitlines(), start=1):
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        raise ValueError(f'line {idx} is not a JSON object')
                    record_count += 1
                if record_count == 0:
                    raise ValueError('empty jsonl fixture')
            else:
                obj = json.loads(text)
                if not isinstance(obj, dict):
                    raise ValueError('json fixture is not an object')
                record_count = 1
        except (ValueError, TypeError) as exc:
            parse_ok = False
            errors.append(f'fixture {rel} parse error: {exc}')
        fixtures_report[rel] = {
            'exists': True,
            'valid': parse_ok and not leaked,
            'records': record_count,
            'sanitized': not leaked,
        }

    return {
        'mode': 'contracts',
        'checked_at': int(time.time()),
        'ok': not errors,
        'endpoints': endpoints_report,
        'fixtures': fixtures_report,
        'errors': errors,
    }


def _run_help_probe(binary, args, *, cwd, env, timeout=15.0):
    """Run `<binary> <args...>` in an isolated temp dir with sanitized environment."""
    t0 = time.monotonic()
    try:
        completed = subprocess.run(
            [binary] + list(args),
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'returncode': None, 'elapsed_ms': int((time.monotonic() - t0) * 1000), 'error': 'timeout', 'output': ''}
    except OSError as exc:
        return {'ok': False, 'returncode': None, 'elapsed_ms': int((time.monotonic() - t0) * 1000), 'error': str(exc), 'output': ''}
    combined = (completed.stdout or '') + '\n' + (completed.stderr or '')
    return {
        'ok': completed.returncode == 0,
        'returncode': completed.returncode,
        'elapsed_ms': int((time.monotonic() - t0) * 1000),
        'error': None if completed.returncode == 0 else f'exit {completed.returncode}',
        'output': combined,
    }


def _run_live_minimal_turn(endpoint, binary, *, cwd, env, timeout=60.0):
    """Run a single minimal read-only turn to verify CLI execution end-to-end."""
    prompt = 'Reply with exactly the word PONG and nothing else. Do not run tools or modify files.'
    if endpoint == 'claude_cli':
        cmd = [binary, '-p', '--output-format', 'json', '--max-turns', '1', prompt]
    elif endpoint == 'codex_cli':
        cmd = [binary, 'exec', '--sandbox', 'read-only', '--json', prompt]
    elif endpoint == 'antigravity_cli':
        cmd = [binary, '-p', prompt]
    else:
        return {'skipped': True, 'ok': True, 'reason': f'no live-minimal probe defined for {endpoint}'}

    t0 = time.monotonic()
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {'skipped': False, 'ok': False, 'returncode': None, 'elapsed_ms': int((time.monotonic() - t0) * 1000), 'error': 'timeout'}
    except OSError as exc:
        return {'skipped': False, 'ok': False, 'returncode': None, 'elapsed_ms': int((time.monotonic() - t0) * 1000), 'error': str(exc)}
    excerpt = ((completed.stdout or '') or (completed.stderr or '')).strip()[:240]
    return {
        'skipped': False,
        'ok': completed.returncode == 0 and bool(excerpt),
        'returncode': completed.returncode,
        'elapsed_ms': int((time.monotonic() - t0) * 1000),
        'excerpt': excerpt,
    }


def run_real_host_smoke(*, live_minimal=False, hosts_filter=None, keep_workdir=False):
    """Probe installed hosts on this machine inside a clean $TMPDIR with stripped env."""
    env = clean_env()
    tmp_base = os.environ.get('TMPDIR') or '/tmp'
    workdir = Path(tempfile.mkdtemp(prefix='tatai-weekly-smoke-', dir=tmp_base))
    try:
        def _clean_runner(cmd, timeout=5.0):
            completed = subprocess.run(
                cmd,
                cwd=str(workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
            return completed.returncode, completed.stdout or '', completed.stderr or ''

        registry = HostRegistry(runner=_clean_runner)
        detections = registry.detect_all(refresh=True)
        selected_hosts = set(hosts_filter) if hosts_filter else set(detections.keys())

        endpoints_out = {}
        flag_checks_out = {}
        live_out = {}
        warnings = []
        failures = []

        for host_id, det in detections.items():
            if host_id not in selected_hosts:
                continue
            for ep, info in (det.get('endpoints') or {}).items():
                status = info.get('supported_status')
                endpoints_out[ep] = {
                    'host': host_id,
                    'installed': bool(info.get('installed')),
                    'version': info.get('version'),
                    'verified_range': info.get('verified_range'),
                    'supported_status': status,
                    'status_message': info.get('status_message'),
                    'path': info.get('path'),
                }
                if status == STATUS_UNVERIFIED:
                    warnings.append(f'{ep} 版本 {info.get("version") or "unknown"} 处于未验证区间 ({info.get("verified_range")})')
                if not info.get('installed') or ep not in CLI_HELP_CHECKS:
                    continue
                binary = info.get('path')
                if not binary:
                    continue
                ep_flag_results = []
                for check in CLI_HELP_CHECKS[ep]:
                    probe = _run_help_probe(binary, check['args'], cwd=workdir, env=env)
                    haystack = probe['output']
                    missing_req = [tok for tok in check['required_tokens'] if tok not in haystack]
                    present_opt = [tok for tok in check['optional_tokens'] if tok in haystack]
                    check_ok = probe['ok'] and not missing_req
                    if not check_ok:
                        failures.append(f'{ep} {check["name"]} 标志核验失败: missing={missing_req}, err={probe["error"]}')
                    ep_flag_results.append({
                        'name': check['name'],
                        'ok': check_ok,
                        'returncode': probe['returncode'],
                        'elapsed_ms': probe['elapsed_ms'],
                        'missing_required': missing_req,
                        'present_optional': present_opt,
                        'error': probe['error'],
                    })
                flag_checks_out[ep] = ep_flag_results
                if live_minimal:
                    live_res = _run_live_minimal_turn(ep, binary, cwd=workdir, env=env)
                    live_out[ep] = live_res
                    if not live_res.get('ok'):
                        failures.append(f'{ep} live-minimal 冒烟失败: {live_res}')

        return {
            'mode': 'real_host_live' if live_minimal else 'real_host_probe',
            'checked_at': int(time.time()),
            'workdir': str(workdir),
            'ok': not failures,
            'endpoints': endpoints_out,
            'flag_checks': flag_checks_out,
            'live_minimal': live_out,
            'warnings': warnings,
            'failures': failures,
            'summary': {
                'supported': sum(1 for v in endpoints_out.values() if v['supported_status'] == STATUS_SUPPORTED),
                'unverified': sum(1 for v in endpoints_out.values() if v['supported_status'] == STATUS_UNVERIFIED),
                'not_installed': sum(1 for v in endpoints_out.values() if v['supported_status'] == STATUS_NOT_INSTALLED),
            },
        }
    finally:
        if not keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='塔台 v1.0 定期真机宿主契约检查与冒烟工具（默认离线/跳过，真机模式需 TATAI_REAL_HOST_TESTS=1）',
    )
    parser.add_argument(
        '--check-contracts',
        action='store_true',
        help='离线核验宿主适配契约与 tests/fixtures/replay 合成样本库（不调用真实宿主二进制）',
    )
    parser.add_argument(
        '--live-minimal',
        action='store_true',
        help='在 TATAI_REAL_HOST_TESTS=1 下追加单轮只读真机冒烟调用',
    )
    parser.add_argument(
        '--hosts',
        default='',
        help='逗号分隔限定探测宿主（如 codex,claude,antigravity,trae）；默认全部',
    )
    parser.add_argument(
        '--output',
        default='',
        help='可选：将结构化 JSON 诊断报告写入指定文件路径',
    )
    parser.add_argument(
        '--keep-workdir',
        action='store_true',
        help='保留 $TMPDIR 下的临时测试目录便于排查',
    )
    args = parser.parse_args(argv)

    if args.check_contracts:
        report = check_contracts()
        exit_code = 0 if report['ok'] else 1
    elif os.environ.get('TATAI_REAL_HOST_TESTS') != '1':
        report = {
            'mode': 'skipped',
            'checked_at': int(time.time()),
            'ok': not args.live_minimal,
            'reason': '未设置 TATAI_REAL_HOST_TESTS=1，跳过真机宿主探测；如需离线核验请传入 --check-contracts。',
        }
        exit_code = 2 if args.live_minimal else 0
    else:
        hosts_filter = [item.strip() for item in args.hosts.split(',') if item.strip()] or None
        report = run_real_host_smoke(
            live_minimal=args.live_minimal,
            hosts_filter=hosts_filter,
            keep_workdir=args.keep_workdir,
        )
        exit_code = 0 if report['ok'] else 1

    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + '\n', encoding='utf-8')
    print(rendered)
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
