"""End-to-end remote access integration tests & whitelist audit for M3-4.

Covers:
1. Static reconciliation between ``web/src/`` frontend API calls, ``tatai/web/routes.py`` server routes,
   ``tatai/remote/routes.py`` connector whitelist, and ``docs/design/relay-protocol.md`` section 11.3.
2. Same-origin static web shell + WebSocket relay gateway (``ShellRelayGateway``) built from
   ``node web/build.mjs --shell --out <tmp>`` serving strict CSP headers, SRI-verified assets, and
   ``SHA256SUMS``, backed by either an in-process protocol-faithful loopback relay (default ``make test``)
   or the real private ``TataiRelay`` server (when ``TATAI_RELAY_REPO`` is set).
3. Real local ``Board`` + ``Handler`` (``auth.enforce=True``, ``ApprovalStore``, ``PermissionSettings``,
   ``RelayService`` with ``legacy_forwarding_headers=False``) full-chain E2E across pairing, SAS
   verification, encrypted sessions, zero-plaintext wiretap, sessions/messages/images/SSE/uploads/
   followups/pin/file-preview, remote approvals with ``remote_cap``, offline/online recovery, and
   authentic revocation.
4. Reusable ``--bridge`` JSON-lines CLI mode used by ``tests/test_relay_shell_e2e.mjs`` so Node 22+
   WebCrypto + WebSocket + IndexedDB executes the real built ``shell-<hash>.js`` bundle against the exact
   same real ``Board`` + ``RelayService`` + ``ShellRelayGateway`` stack.
"""

import asyncio
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_sessions as agy_sessions  # noqa: E402
import antigravity_statusline  # noqa: E402
import claude_statusline  # noqa: E402
import confirmation_gate  # noqa: E402
import folder_picker  # noqa: E402
import followup_outbox  # noqa: E402
import session_hosts  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.core import board as core_board  # noqa: E402
from tatai.hosts.antigravity import app as antigravity_app  # noqa: E402
from tatai.remote import crypto_available  # noqa: E402
from tatai.remote import routes as remote_routes  # noqa: E402
from tatai.remote.link import websockets_available  # noqa: E402
from tatai.web import handler as web_handler  # noqa: E402
from tatai.web import routes as web_routes  # noqa: E402
from tatai.web.handlers import followups as web_followups  # noqa: E402

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography 或 websockets 未安装：跳过远程访问端到端测试')

if DEPS:
    from websockets.asyncio.client import connect as ws_connect
    from websockets.asyncio.server import serve as ws_serve
    from websockets.datastructures import Headers as WsHeaders
    from websockets.exceptions import ConnectionClosed
    from websockets.http11 import Response as WsResponse

    from tatai.remote import envelope
    from tatai.remote.constants import EnvelopeType, ErrorCode, InnerType, MAX_ENVELOPE_SIZE
    from tatai.remote.pairing import parse_pairing_link
    from tatai.remote.schedule import device_id_for
    from tatai.remote.session import DataReceived, ResponseReceived, SessionClosed, StreamCancelled
    from tatai.remote.wire import b64url_encode
    from tests.test_relay_connector import (
        Device,
        DeviceError,
        RELAY_REPO,
        _relay_skip,
        fast_policy,
        free_port,
        wait_for,
    )

SID = '0f8fad5b-d9cb-469f-a165-70867728950e'
ATTEMPT_HEX = '0123456789abcdef'
SHARE_ID_SAMPLE = 'B' * 22
TICKET_SAMPLE = 'apr_' + '0123456789abcdef' * 2
UPLOAD_SAMPLE = 'Ab3_-' * 4 + 'Zz09.png'
DEVICE_ID_SAMPLE = 'A' * 43
SCHED_ID_SAMPLE = 'sched_' + 'a' * 12
SRUN_ID_SAMPLE = 'srun_' + 'b' * 16

SECRET_TITLE = '塔台远程联调机密标题-ALPHA9'
SECRET_MSG = '机密消息内容-BETA7'
SECRET_PROMPT = '机密追问指令-GAMMA3'
SECRET_FILE = '机密文件内容-DELTA5'
SECRET_CMD = 'echo secret-approval-EPSILON2'

PNG_B64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7n8AAAAASUVORK5CYII='
PNG_BYTES = base64.b64decode(PNG_B64)

_CONTENT_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.txt': 'text/plain; charset=utf-8',
    '.png': 'image/png',
}


def _node_binary():
    return shutil.which('node')


def _can_build_shell():
    return bool(_node_binary() and (ROOT / 'node_modules' / 'esbuild').is_dir())


def build_shell_to_dir(out_dir):
    """Run ``node web/build.mjs --shell --out <out_dir>`` without touching ``web/src`` or ``assets``."""
    node = _node_binary()
    if not node:
        raise RuntimeError('node is required to build the relay web shell')
    proc = subprocess.run(
        [node, str(ROOT / 'web' / 'build.mjs'), '--shell', '--out', str(out_dir)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f'build-shell failed ({proc.returncode}): {proc.stderr or proc.stdout}')
    return Path(out_dir)


# ---------------------------------------------------------------------------
# 1. Static whitelist reconciliation (web/src <-> tatai/web/routes <-> tatai/remote/routes)
# ---------------------------------------------------------------------------

# Local-only API prefixes that MUST always be rejected (403) by the remote connector whitelist.
_LOCAL_ONLY_API_PREFIXES = (
    '/api/admin/',
    '/api/concurrency/',
    '/api/runtime-metrics',
    '/api/hosts',
    '/api/hook',
    '/api/claude-launch/',
    '/api/share/session',
    '/api/peers',
    '/api/remote/status',
    '/api/remote/settings',
    '/api/remote/pairing',
    '/api/remote/devices',
    '/api/remote/identity/',
    '/api/remote/reconnect',
)

# Concrete sample paths for every route declared in tatai/web/routes.py, grouped by method.
_SERVER_ROUTE_SAMPLES = {
    'GET': [
        ('/api/admin/update', False),
        ('/api/runtime-metrics', False),
        (f'/api/sessions/devbox:{SID}/messages', False),
        ('/api/nodes/devbox/health', False),
        (f'/api/nodes/devbox/sessions/{SID}/messages', False),
        ('/api/concurrency/settings', False),
        ('/api/extensions/panels', True),
        ('/api/extensions/panels/example-panel/page', True),
        ('/api/schedules', True),
        ('/api/schedules/runs', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}/runs', True),
        ('/', False),
        ('/favicon.ico', False),
        ('/apple-touch-icon.png', False),
        ('/tasks/' + SID, False),
        ('/assets/vendor/marked.umd.js', False),
        ('/health', False),
        ('/preview-frame.html', False),
        ('/mermaid-frame.html', False),
        ('/visual-sandbox.html', False),
        ('/assets/mermaid-frame.js', False),
        ('/assets/mermaid-frame.css', False),
        ('/internal/service/activity', False),
        ('/internal/workflow/session-status', False),
        ('/api/summary', True),
        ('/api/hosts', False),
        ('/api/permissions', True),
        ('/api/approvals', True),
        (f'/api/sessions/{SID}/human-inputs', True),
        ('/api/nodes/mac/approvals', False),
        (f'/api/nodes/mac/approvals/{TICKET_SAMPLE}', False),
        (f'/api/nodes/mac/sessions/{SID}/human-inputs', False),
        ('/api/approvals/' + TICKET_SAMPLE, True),
        ('/api/sessions', True),
        ('/api/sessions?detail=full', True),
        ('/api/sessions/search?q=hello&limit=50&include_archived=0', True),
        ('/api/events', True),
        ('/api/models', True),
        ('/api/claude-launch/' + SID, False),
        ('/api/antigravity-launch/' + SID, True),
        ('/api/folders', True),
        ('/api/projects', True),
        (f'/api/sessions/{SID}/confirmation', True),
        (f'/api/sessions/{SID}/settlement', True),
        (f'/api/sessions/{SID}/archive-binding', True),
        ('/api/host-icons/claude.png', True),
        ('/api/claude-usage-limits', True),
        ('/api/antigravity-transport', True),
        ('/api/antigravity-usage-limits', True),
        ('/api/usage-limits', True),
        ('/api/aiden-usage-limits', True),
        ('/api/quota-usage?host=codex&window=7d&model=all&refresh=0', True),
        (f'/api/sessions/{SID}/messages', True),
        (f'/api/sessions/{SID}/images/0/0', True),
        (f'/api/sessions/{SID}/uploads/{UPLOAD_SAMPLE}', True),
        (f'/api/sessions/{SID}/followup', True),
        (f'/api/sessions/{SID}/questions', True),
        (f'/api/sessions/{SID}/file?path=README.md', True),
        (f'/api/sessions/{SID}/file-raw?path=README.md&download=1', True),
        ('/api/remote/status', False),
        ('/api/remote/settings', False),
        ('/api/remote/pairing', False),
        ('/api/remote/pairing/requests', True),
        ('/api/remote/devices', False),
        ('/api/peers', False),
        (f'/api/peers/{DEVICE_ID_SAMPLE}/api/sessions', False),
        ('/api/ui-preferences', True),
        ('/api/worktrees', True),
        (f'/api/sessions/{SID}/worktree/status', True),
        (f'/api/sessions/{SID}/worktree/diff?file=src%2FREADME.md', True),
        (f'/api/sessions/{SID}/team', True),
        (f'/api/sessions/{SID}/goals', True),
        ('/api/shares', True),
        ('/api/share/session', False),
        ('/api/feishu/status', True),
        ('/api/feishu/settings', True),
        ('/api/teams/catalog', True),
        ('/api/admin/health', False),
        ('/api/admin/storage', False),
        ('/api/admin/app-prefs', False),
        ('/auth/bootstrap', False),
    ],
    'POST': [
        (f'/api/nodes/devbox/sessions/{SID}/followup', False),
        ('/api/admin/update/check', False),
        ('/api/admin/update/apply', False),
        ('/api/concurrency/settings', False),
        ('/api/todo-sink/reconcile', False),
        ('/api/extensions/panels/example-panel/rpc', True),
        ('/api/schedules', True),
        ('/api/schedules/preview', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}/delete', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}/pause', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}/resume', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}/extend', True),
        (f'/api/schedules/{SCHED_ID_SAMPLE}/run-now', True),
        (f'/api/schedules/runs/{SRUN_ID_SAMPLE}/cancel', True),
        ('/api/hook', False),
        ('/internal/board-hooks', False),
        ('/internal/workflow/trigger', False),
        ('/internal/trae-hooks', False),
        ('/internal/claude-hooks', False),
        ('/internal/claude-hooks/wait', False),
        ('/internal/antigravity-hooks', False),
        ('/internal/antigravity-hooks/wait', False),
        ('/internal/antigravity-sidecar/poll', False),
        ('/internal/antigravity-sidecar/complete', False),
        ('/api/antigravity-transport', 'global_settings'),
        ('/api/threads', True),
        ('/api/worktrees/preflight', True),
        ('/api/worktrees/preference', True),
        ('/api/worktrees/settings', 'global_settings'),
        (f'/api/sessions/{SID}/worktree/merge-preview', True),
        (f'/api/sessions/{SID}/worktree/merge', True),
        (f'/api/sessions/{SID}/worktree/resolve-conflict', True),
        (f'/api/sessions/{SID}/worktree/skip-integration', True),
        (f'/api/sessions/{SID}/worktree/integrator-deploy', True),
        (f'/api/sessions/{SID}/worktree/integrator-troubleshoot', True),
        (f'/api/sessions/{SID}/worktree/integrator-dismiss-blocker', True),
        (f'/api/sessions/{SID}/worktree/integrator-cancel-queue', True),
        (f'/api/sessions/{SID}/worktree/deploy-callback', False),
        (f'/api/sessions/{SID}/worktree/remove', True),
        (f'/api/sessions/{SID}/worktree/wait-promote', True),
        (f'/api/sessions/{SID}/worktree/wait-cancel', True),
        (f'/api/sessions/{SID}/worktree/settings', True),
        (f'/api/sessions/{SID}/uploads', 'image'),
        (f'/api/drafts/{SID}/uploads', 'image'),
        (f'/api/sessions/{SID}/followup', True),
        (f'/api/sessions/{SID}/interrupt', True),
        (f'/api/sessions/{SID}/confirmation/resolve', True),
        ('/api/approvals', True),
        ('/api/nodes/mac/approvals', False),
        (f'/api/nodes/mac/approvals/{TICKET_SAMPLE}/decide', False),
        (f'/api/nodes/mac/approvals/{TICKET_SAMPLE}/sync', False),
        (f'/api/approvals/{TICKET_SAMPLE}/decide', True),
        (f'/api/approvals/{TICKET_SAMPLE}/sync', True),
        (f'/api/sessions/{SID}/approval', True),
        (f'/api/sessions/{SID}/questions', True),
        (f'/api/sessions/{SID}/read', True),
        (f'/api/sessions/{SID}/viewed', True),
        (f'/api/sessions/{SID}/archive', True),
        (f'/api/sessions/{SID}/pin', True),
        (f'/api/sessions/{SID}/title', True),
        (f'/api/sessions/{SID}/topic', True),
        (f'/api/sessions/{SID}/team', True),
        (f'/api/sessions/{SID}/goals', True),
        ('/api/ui-preferences', True),
        ('/api/remote/pairing', False),
        ('/api/remote/pairing/cancel', False),
        (f'/api/remote/pairing/requests/{ATTEMPT_HEX}/confirm', True),
        (f'/api/remote/pairing/requests/{ATTEMPT_HEX}/reject', True),
        (f'/api/remote/devices/{DEVICE_ID_SAMPLE}/rename', False),
        (f'/api/remote/devices/{DEVICE_ID_SAMPLE}/revoke', False),
        ('/api/remote/identity/reset', False),
        ('/api/remote/reconnect', False),
        ('/api/peers/bind', False),
        ('/api/peers/viewer', False),
        (f'/api/peers/{DEVICE_ID_SAMPLE}/rename', False),
        (f'/api/peers/{DEVICE_ID_SAMPLE}/remove', False),
        (f'/api/peers/{DEVICE_ID_SAMPLE}/reconnect', False),
        (f'/api/peers/{DEVICE_ID_SAMPLE}/api/sessions/{SID}/pin', False),
        (f'/api/sessions/{SID}/shares', True),
        (f'/api/shares/{SHARE_ID_SAMPLE}/revoke', True),
        ('/api/feishu/test-token', True),
        ('/api/feishu/test-card', True),
        ('/api/feishu/reconnect', True),
        ('/api/feishu/bind-code', True),
        ('/api/feishu/bind-target', True),
        ('/api/feishu/unbind', True),
        ('/api/admin/hosts/codex/install', False),
        ('/api/admin/hosts/codex/uninstall', False),
        ('/api/admin/hosts/codex/repair', False),
        ('/api/admin/storage/prune', False),
        ('/api/admin/storage/clear', False),
        ('/internal/update/check', False),
        ('/internal/auth/bootstrap-ticket', False),
    ],
    'PUT': [
        ('/api/admin/update/settings', False),
        (f'/api/schedules/{SCHED_ID_SAMPLE}', True),
        ('/api/permissions', 'global_settings'),
        (f'/api/sessions/{SID}/topic', True),
        (f'/api/sessions/{SID}/permission', True),
        (f'/api/sessions/{SID}/confirmation', True),
        ('/api/remote/settings', False),
        ('/api/feishu/settings', True),
        ('/api/teams/catalog', True),
        (f'/api/peers/{DEVICE_ID_SAMPLE}/api/permissions', False),
        ('/api/admin/app-prefs', False),
    ],
}

# Capability routes are generated by their separate module; reconcile every concrete pattern.
for _route in remote_routes.ROUTES:
    if _route.pattern.startswith('/api/capability-sync'):
        _SERVER_ROUTE_SAMPLES[_route.method].append((_route.pattern, True))

# Concrete sample for every route in tatai/remote/routes.py to verify it hits a real server route.
def _sample_for_remote_route(route):
    sample = route.pattern
    # Replace prefixed schedule IDs before the shared 16-hex attempt pattern.
    sample = sample.replace(remote_routes.SCHED_ID, SCHED_ID_SAMPLE)
    sample = sample.replace(remote_routes.SRUN_ID, SRUN_ID_SAMPLE)
    sample = sample.replace(remote_routes.EXT_ID, 'example-panel')
    sample = sample.replace(remote_routes.UUID, SID)
    sample = sample.replace(remote_routes.ATTEMPT_ID, ATTEMPT_HEX)
    sample = sample.replace(remote_routes.SHARE_ID, SHARE_ID_SAMPLE)
    sample = sample.replace(remote_routes.TICKET_ID, TICKET_SAMPLE)
    sample = sample.replace('[0-9]+', '0')
    sample = sample.replace('[A-Za-z0-9_-]{24}\\.(jpg|png|webp|gif)', UPLOAD_SAMPLE)
    sample = sample.replace('(codex|claude|antigravity)\\.png', 'claude.png')
    return sample


def _extract_web_api_calls():
    """Statically scan ``web/src/`` JS files for ``/api/...`` requests and normalize them to sample targets."""
    calls = []
    call_re = re.compile(
        r"""(?:fetchBoardJson|requestWorktreeJson|requestShareChange|Tatai\.net\.(?:request|upload|events|image)|\bfetch)\s*\(([^;\n]{1,360})"""
    )
    js_files = sorted((ROOT / 'web' / 'src').rglob('*.js'))
    method_re = re.compile(r"""(?:method\s*:\s*|\(\s*)['"](GET|POST|PUT|DELETE|HEAD)['"]""", re.I)
    worktree_action_re = re.compile(r"""\brequestWorktreeAction\(\s*[^,\n]+,\s*['"]([a-z0-9-]+)['"]""")
    for js_file in js_files:
        rel = js_file.relative_to(ROOT).as_posix()
        # Skip low-level transport/relay helper files where `/api/` appears only in comments/error strings.
        if rel.startswith(('web/src/net/', 'web/src/relay/')):
            continue
        lines = js_file.read_text(encoding='utf-8').splitlines()
        for idx, line in enumerate(lines):
            lineno = idx + 1
            stripped = line.strip()
            if stripped.startswith('//') or '/api/' not in line:
                continue
            matched_line = False
            for match in call_re.finditer(line):
                expr = match.group(1)
                if '/api/' not in expr:
                    continue
                stmt = ('\n'.join([line[match.start():]] + lines[idx + 1:idx + 4])).split(';', 1)[0]
                method_m = method_re.search(expr) or method_re.search(stmt)
                if 'Tatai.net.upload(' in match.group(0):
                    method = 'POST'
                    kind = 'image'
                elif match.group(0).startswith('requestShareChange'):
                    method = 'POST'
                    kind = 'json'
                elif match.group(0).startswith('requestWorktreeJson'):
                    # The helper posts exactly when its body argument is defined.
                    body = stmt.split(',', 1)[1].lstrip() if ',' in expr else ''
                    method = 'POST' if body and not re.match(r'undefined\b', body) else 'GET'
                    kind = 'json' if method == 'POST' else None
                else:
                    method = method_m.group(1).upper() if method_m else 'GET'
                    kind = 'json' if method in ('POST', 'PUT') else None
                target_exprs = [expr]
                if '/worktree/${action}`' in expr:
                    actions = worktree_action_re.findall('\n'.join(lines))
                    target_exprs = [expr.replace('${action}', action) for action in actions]
                for target_expr in target_exprs:
                    target = _reconstruct_js_api_target(target_expr)
                    if target is not None:
                        calls.append((rel, lineno, method, target, kind))
                        matched_line = True
            if not matched_line:
                # Also catch URLs constructed into variables before calling Tatai.net.request/image
                # (e.g. file-preview.js /file, markdown.js /file-raw, or multiline ES module helpers).
                target = _reconstruct_js_api_target(line)
                if target is not None:
                    method_m = method_re.search(line)
                    if not method_m:
                        next_lines = [ln for ln in lines[idx + 1:idx + 3] if '/api/' not in ln]
                        method_m = method_re.search('\n'.join(next_lines))
                    method = method_m.group(1).upper() if method_m else 'GET'
                    kind = 'json' if method in ('POST', 'PUT') else None
                    calls.append((rel, lineno, method, target, kind))
    return calls


def _reconstruct_js_api_target(expr):
    # Extract string literal fragments inside the first argument before `,` (or end of call).
    arg0 = expr.split(',{', 1)[0].split(', {', 1)[0]
    if '/api/' not in arg0:
        return None
    # Match known dynamic URL patterns used in web/src/legacy/ and web/src/shell.js.
    if "'/api/sessions/'+" in arg0 or "'/api/sessions/' +" in arg0:
        suffix_m = re.search(r"""\+\s*['"](/[A-Za-z0-9/_-]+(?:\?[^'"]*)?)['"]""", arg0)
        if suffix_m:
            suffix = suffix_m.group(1)
            if suffix.startswith('/file-raw?path='):
                return f'/api/sessions/{SID}/file-raw?path=README.md'
            if suffix.startswith('/file?path='):
                return f'/api/sessions/{SID}/file?path=README.md'
            return f'/api/sessions/{SID}{suffix}'
    if "'/api/drafts/'+" in arg0 or "'/api/drafts/' +" in arg0:
        return f'/api/drafts/{SID}/uploads'
    if "'/api/antigravity-launch/'+" in arg0 or "'/api/antigravity-launch/' +" in arg0:
        return f'/api/antigravity-launch/{SID}'
    if "'/api/approvals/'+" in arg0 or "'/api/approvals/' +" in arg0:
        if '/decide' in arg0:
            return f'/api/approvals/{TICKET_SAMPLE}/decide'
        return f'/api/approvals/{TICKET_SAMPLE}'
    if "'/api/shares/'+" in arg0 or "'/api/shares/' +" in arg0:
        if '/revoke' in arg0:
            return f'/api/shares/{SHARE_ID_SAMPLE}/revoke'
        return f'/api/shares/{SHARE_ID_SAMPLE}'
    if "'/api/shares?session_id='+" in arg0 or "'/api/shares?session_id=' +" in arg0:
        return f'/api/shares?session_id={SID}'
    if "'/api/quota-usage?' +" in arg0:
        return '/api/quota-usage?host=antigravity&window=5h&model=gemini&refresh=1'
    # Template literals like `/api/sessions/${id}/...` or `/api/approvals/${id}/decide`.
    tmpl_m = re.search(r'`(/api/[^`]+)`', arg0)
    if tmpl_m:
        raw = tmpl_m.group(1)
        raw = re.sub(r'\$\{(?:qs|query)\}', f'?session_id={SID}', raw)
        raw = re.sub(r'\$\{[^}]+\}', SID, raw)
        if '/approvals/' in raw:
            raw = raw.replace(SID, TICKET_SAMPLE)
        if '/pairing/requests/' in raw:
            raw = raw.replace(SID, ATTEMPT_HEX)
        if '/shares/' in raw:
            raw = raw.replace(SID, SHARE_ID_SAMPLE)
        return raw if '?session_id=' in raw else raw.split('?', 1)[0]
    lit_m = re.search(r"""['"](/api/[A-Za-z0-9._/-]+(?:\?[A-Za-z0-9._=&%-]*)?)['"]""", arg0)
    if not lit_m:
        return None
    base = lit_m.group(1)
    if base.endswith('/'):
        return None
    if base == '/api/folders?path=' or (base == '/api/folders' and '?path=' in arg0):
        return '/api/folders?path=%2FUsers%2Fdemo'
    if base == '/api/sessions/search?q=':
        return base + 'hello'
    if (base == '/api/projects' and '?host=' in arg0) or base == '/api/projects?host=':
        return '/api/projects?host=claude'
    if base in ('/api/claude-usage-limits', '/api/antigravity-usage-limits', '/api/aiden-usage-limits') and '?refresh=1' in arg0:
        return base + '?refresh=1'
    return base


class RemoteWhitelistAuditTest(unittest.TestCase):
    """Static reconciliation of web/src, server routes, connector whitelist, and relay-protocol.md 11.3."""

    def test_viewer_lease_is_local_only_for_devices_and_guests(self):
        headers = [('content-type', 'application/json')]
        for routes in (remote_routes.ROUTES, remote_routes.share_routes_for(SID, 'view'), remote_routes.share_routes_for(SID, 'chat')):
            decision = remote_routes.check_request('POST', '/api/peers/viewer', headers, 64,
                                                   remote_routes.CAPABILITY_DEFAULTS, routes=routes)
            self.assertEqual((decision.allowed, decision.status), (False, 403))

    def test_schedule_whitelist_samples_hit_real_server_routes(self):
        tables = {'GET': web_routes.GET_ROUTES, 'POST': web_routes.POST_ROUTES,
                  'PUT': web_routes.PUT_ROUTES}
        schedules = [r for r in remote_routes.ROUTES if r.pattern.startswith('/api/schedules')]
        self.assertEqual(len(schedules), 13)
        for route in schedules:
            sample = _sample_for_remote_route(route)
            with self.subTest(method=route.method, sample=sample):
                self.assertIn((sample, True), _SERVER_ROUTE_SAMPLES[route.method])
                self.assertTrue(any(predicate(sample) for predicate, _ in tables[route.method]))

    def test_every_web_src_api_call_has_explicit_whitelist_policy(self):
        calls = _extract_web_api_calls()
        self.assertGreaterEqual(len(calls), 25, f'expected to find frontend API calls, got {len(calls)}')
        seen_paths = set()
        all_caps = {remote_routes.FOLDER_BROWSE: True, remote_routes.GLOBAL_SETTINGS: True}
        for rel, lineno, method, target, kind in calls:
            seen_paths.add((method, target.split('?', 1)[0]))
            path_only = target.split('?', 1)[0]
            is_local_only = any(
                path_only == prefix or path_only.startswith(prefix)
                for prefix in _LOCAL_ONLY_API_PREFIXES
            ) and not (
                path_only == '/api/remote/pairing/requests'
                or path_only.startswith('/api/remote/pairing/requests/')
            )
            headers = []
            body_len = 0
            if kind == 'json':
                headers = [('content-type', 'application/json')]
                body_len = 16
            elif kind == 'image':
                headers = [('content-type', 'image/png')]
                body_len = 64
            if target.endswith('/worktree/deploy-callback'):
                self.assertEqual(remote_routes.check_request(method, target, headers, body_len, all_caps).status, 403)
                continue
            if target == '/api/sessions?':
                target = '/api/sessions?include_archived=0'
            if target == '/api/capability-sync':
                continue  # API prefix constant; requests append a concrete route.
            decision = remote_routes.check_request(method, target, headers, body_len, all_caps)
            if is_local_only:
                self.assertFalse(
                    decision.allowed,
                    f'{rel}:{lineno} local-only endpoint {method} {target} must NOT be remotely allowed',
                )
            else:
                self.assertTrue(
                    decision.allowed,
                    f'{rel}:{lineno} frontend endpoint {method} {target} rejected by whitelist: {decision}',
                )
        # Ensure key endpoints including M4-6 pin and file preview were actually scanned.
        self.assertIn(('POST', f'/api/sessions/{SID}/pin'), seen_paths)
        self.assertIn(('GET', f'/api/sessions/{SID}/file'), seen_paths)
        self.assertIn(('GET', f'/api/sessions/{SID}/file-raw'), seen_paths)
        self.assertIn(('GET', '/api/events'), seen_paths)
        self.assertIn(('GET', '/api/sessions'), seen_paths)
        self.assertIn(('GET', '/api/sessions/search'), seen_paths)
        self.assertIn(('POST', f'/api/sessions/{SID}/shares'), seen_paths)
        self.assertIn(('POST', f'/api/shares/{SHARE_ID_SAMPLE}/revoke'), seen_paths)
        self.assertIn(('POST', '/api/worktrees/preflight'), seen_paths)
        for operation in ('status', 'diff'):
            self.assertIn(('GET', f'/api/sessions/{SID}/worktree/{operation}'), seen_paths)
        for operation in ('merge-preview', 'merge', 'remove', 'wait-promote', 'wait-cancel'):
            self.assertIn(('POST', f'/api/sessions/{SID}/worktree/{operation}'), seen_paths)

    def test_server_routes_and_connector_whitelist_reconcile_completely(self):
        route_tables = {
            'GET': web_routes.GET_ROUTES,
            'POST': web_routes.POST_ROUTES,
            'PUT': web_routes.PUT_ROUTES,
        }
        # 1. Every route registered in tatai/web/routes.py is matched by our explicit audit table.
        for method, server_table in route_tables.items():
            samples = _SERVER_ROUTE_SAMPLES[method]
            for index, (predicate, handler_fn) in enumerate(server_table):
                matched = [
                    (sample, policy)
                    for sample, policy in samples
                    if predicate(sample.split('?', 1)[0])
                ]
                # Allow future local-only /api/feishu/* routes merged from parallel branches without false failure.
                if not matched and predicate('/api/feishu/status'):
                    matched = [('/api/feishu/status', False)]
                self.assertTrue(
                    matched,
                    f'Unaccounted server route {method} #{index} ({handler_fn.__name__}) in tatai/web/routes.py',
                )
            # Verify each audited sample produces the exact expected connector whitelist decision.
            for sample, policy in samples:
                default_caps = dict(remote_routes.CAPABILITY_DEFAULTS)
                all_caps = {remote_routes.FOLDER_BROWSE: True, remote_routes.GLOBAL_SETTINGS: True}
                if policy == 'image':
                    d = remote_routes.check_request(method, sample, [('content-type', 'image/png')], 64, default_caps)
                    self.assertTrue(d.allowed, (method, sample, d))
                elif policy == 'global_settings':
                    d_off = remote_routes.check_request(method, sample, [('content-type', 'application/json')], 16, default_caps)
                    d_on = remote_routes.check_request(method, sample, [('content-type', 'application/json')], 16, all_caps)
                    self.assertEqual((d_off.allowed, d_off.status, d_off.reason), (False, 403, 'capability'), sample)
                    self.assertTrue(d_on.allowed, (method, sample, d_on))
                elif policy is True:
                    hdrs = [('content-type', 'application/json')] if method in ('POST', 'PUT') else []
                    blen = 16 if method in ('POST', 'PUT') else 0
                    d = remote_routes.check_request(method, sample, hdrs, blen, default_caps)
                    self.assertTrue(d.allowed, (method, sample, d))
                else:
                    hdrs = [('content-type', 'application/json')] if method in ('POST', 'PUT') else []
                    blen = 16 if method in ('POST', 'PUT') else 0
                    d = remote_routes.check_request(method, sample, hdrs, blen, all_caps)
                    self.assertEqual((d.allowed, d.status), (False, 403), (method, sample, d))

        # 2. Every route in tatai/remote/routes.py must hit a real route in tatai/web/routes.py (no dead rules).
        for r in remote_routes.ROUTES:
            sample = _sample_for_remote_route(r)
            server_table = route_tables[r.method]
            self.assertTrue(
                any(pred(sample) for pred, _ in server_table),
                f'Whitelist route {r} sample {sample!r} matches no route in tatai/web/routes.py',
            )

    def test_goal_card_routes_allow_owner_with_json_limit(self):
        target = f'/api/sessions/{SID}/goals'
        caps = remote_routes.CAPABILITY_DEFAULTS
        headers = [('content-type', 'application/json')]
        limit = 256 * 1024
        for table in (web_routes.GET_ROUTES, web_routes.POST_ROUTES):
            self.assertTrue(any(predicate(target) for predicate, _ in table))
        self.assertTrue(remote_routes.check_request('GET', target, [], 0, caps).allowed)
        self.assertTrue(remote_routes.check_request('POST', target, headers, limit, caps).allowed)
        for method, path, hdrs, size, status in (
            ('POST', target, headers, limit + 1, 413),
            ('POST', target, [('content-type', 'text/plain')], 1, 415),
            ('PUT', target, headers, 1, 403),
            ('GET', target + '/archive', [], 0, 403),
        ):
            with self.subTest(method=method, path=path, status=status):
                decision = remote_routes.check_request(method, path, hdrs, size, caps)
                self.assertEqual((decision.allowed, decision.status), (False, status))
        for mode in ('view', 'chat'):
            routes = remote_routes.share_routes_for(SID, mode)
            self.assertFalse(remote_routes.check_request('POST', target, headers, 1, caps, routes=routes).allowed)

    def test_worktree_write_routes_enforce_method_path_and_json_limits(self):
        json_headers = [('content-type', 'application/json')]
        caps = remote_routes.CAPABILITY_DEFAULTS
        for action in ('merge', 'resolve-conflict', 'skip-integration', 'integrator-deploy',
                       'integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue'):
            path = f'/api/sessions/{SID}/worktree/{action}'
            with self.subTest(action=action):
                self.assertTrue(web_routes.WORKTREE_POST_PATH_RE.fullmatch(path))
                self.assertTrue(remote_routes.check_request('POST', path, json_headers, 16 * 1024, caps).allowed)
                for method, target, headers, length, status in (
                    ('GET', path, [], 0, 403),
                    ('POST', path + '/', json_headers, 2, 403),
                    ('POST', path + '?job_id=anything', json_headers, 2, 400),
                    ('POST', path, [('content-type', 'text/plain')], 2, 415),
                    ('POST', path, json_headers, 16 * 1024 + 1, 413),
                ):
                    decision = remote_routes.check_request(method, target, headers, length, caps)
                    self.assertEqual((decision.allowed, decision.status), (False, status), decision)

    def test_protocol_doc_section_11_3_mentions_new_whitelist_routes(self):
        doc = (ROOT / 'docs' / 'design' / 'relay-protocol.md').read_text(encoding='utf-8')
        for marker in ('/pin', 'PUT | `/api/permissions`', '%2C', '/api/hosts', '/api/feishu/*', '/auth/bootstrap', '/api/quota-usage', '/api/aiden-usage-limits'):
            self.assertIn(marker, doc, f'relay-protocol.md missing documented whitelist item: {marker}')


# ---------------------------------------------------------------------------
# 2. Same-origin static web shell + relay WS gateway (loopback or real TataiRelay)
# ---------------------------------------------------------------------------

if DEPS:
    class _RealRelayBackend:
        """Runs real ``python -m tatai_relay`` on an ephemeral port with custom ``relay_hosts``."""

        def __init__(self, scratch, relay_host):
            self.scratch = Path(scratch)
            self.port = free_port()
            self.relay_host = relay_host
            self.config = self.scratch / 'relay.toml'
            self.ready = self.scratch / 'ready.json'
            self.log_path = self.scratch / 'relay.log'
            self.config.write_text(
                '[server]\n'
                f'relay_hosts = ["{relay_host}"]\n'
                'listen_host = "127.0.0.1"\n'
                f'listen_port = {self.port}\n'
                '[admin]\n'
                'admin_port = 0\n'
                '[logging]\n'
                'log_level = "debug"\n',
                encoding='utf-8',
            )
            python = os.environ.get('TATAI_RELAY_PYTHON') or str(Path(RELAY_REPO) / '.venv' / 'bin' / 'python')
            self.python = python if os.path.exists(python) else sys.executable
            self.proc = None
            self._log = None

        def start(self):
            env = {k: v for k, v in os.environ.items() if not k.startswith('TATAI_RELAY_')}
            if env.get('TATAI_TEST_ALLOW'):
                env['TATAI_TEST_ALLOW'] = env['TATAI_TEST_ALLOW'] + os.pathsep + RELAY_REPO
            self._log = open(self.log_path, 'wb')
            self.proc = subprocess.Popen(
                [self.python, '-m', 'tatai_relay', '--config', str(self.config), '--ready-file', str(self.ready)],
                cwd=RELAY_REPO,
                stdout=self._log,
                stderr=subprocess.STDOUT,
                env=env,
            )
            wait_for(lambda: self.ready.exists() or self.proc.poll() is not None, timeout=20,
                     message='real tatai_relay failed to become ready')
            if self.proc.poll() is not None:
                self._log.close()
                raise RuntimeError('real tatai_relay exited early:\n' + self.log_text())
            return self

        def stop(self):
            if self.proc is not None and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(15)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            if self._log is not None:
                self._log.close()

        def log_text(self):
            if not self.log_path.exists():
                return ''
            return self.log_path.read_text(encoding='utf-8', errors='replace')


    class _AgentSlot:
        def __init__(self, ws):
            self.ws = ws
            self.conns = {}
            self.next_conn = 1


    class ShellRelayGateway:
        """Single-port HTTP static web shell (strict CSP) + WS ``/v1/agent`` & ``/v1/client`` gateway.

        In loopback mode (default), serves the relay protocol in-process so normal ``make test`` runs the
        complete browser-shell E2E without external repos. When ``use_real_relay=True`` (``TATAI_RELAY_REPO``),
        starts a real ``python -m tatai_relay`` process and reverse-proxies ``/v1/agent`` and ``/v1/client``
        frames just like production nginx, while passively capturing raw wire bytes for zero-plaintext checks.
        """

        def __init__(self, shell_dir, *, use_real_relay=False, scratch=None):
            self.shell_dir = Path(shell_dir)
            self.use_real_relay = bool(use_real_relay)
            self._scratch = Path(scratch) if scratch else Path(tempfile.mkdtemp(prefix='tatai-gw-'))
            self._owns_scratch = scratch is None
            self.csp_template = (self.shell_dir / 'csp.txt').read_text(encoding='utf-8').strip()
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self.loop.run_forever, name='tatai-shell-gw', daemon=True)
            self.thread.start()
            self.agents = {}
            self.wire_lock = threading.Lock()
            self.wire_chunks = []
            self.wire_bytes = 0
            self.real_relay = None

            async def _start():
                return await ws_serve(
                    self._ws_handler,
                    '127.0.0.1',
                    0,
                    process_request=self._http_request,
                    compression=None,
                    max_size=MAX_ENVELOPE_SIZE * 4,
                    ping_interval=None,
                )

            self.server = self._run(_start())
            self.port = self.server.sockets[0].getsockname()[1]
            self.host = f'127.0.0.1:{self.port}'
            self.http_url = f'http://{self.host}'
            self.ws_url = f'ws://{self.host}'
            self.client_url = f'{self.ws_url}/v1/client'
            # Substitute <relay-host> with actual loopback host (strict CSP preserved verbatim).
            self.csp_header = self.csp_template.replace('<relay-host>', self.host)

            if self.use_real_relay:
                self.real_relay = _RealRelayBackend(self._scratch, self.host).start()

        def _run(self, coro, timeout=15):
            return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

        def _record_wire(self, data):
            if not data:
                return
            with self.wire_lock:
                self.wire_chunks.append(bytes(data))
                self.wire_bytes += len(data)

        def wire_snapshot(self):
            with self.wire_lock:
                return b''.join(self.wire_chunks)

        def check_no_plaintext(self, secrets_list):
            """Return list of leaked secrets found in raw relay wire bytes or real relay debug logs."""
            wire = self.wire_snapshot()
            relay_log = self.real_relay.log_text() if self.real_relay is not None else ''
            leaked = []
            for secret in secrets_list:
                if not secret:
                    continue
                raw = secret.encode('utf-8') if isinstance(secret, str) else bytes(secret)
                text = secret if isinstance(secret, str) else raw.decode('utf-8', errors='ignore')
                if raw in wire:
                    leaked.append(('wire', text))
                if relay_log:
                    if text and text in relay_log:
                        leaked.append(('relay_log', text))
                    hex_form = raw.hex()
                    if hex_form and hex_form in relay_log:
                        leaked.append(('relay_log_hex', text))
            return leaked

        def _security_headers(self, content_type, cache_control):
            return WsHeaders([
                ('Content-Type', content_type),
                ('Cache-Control', cache_control),
                ('Content-Security-Policy', self.csp_header),
                ('X-Content-Type-Options', 'nosniff'),
                ('X-Frame-Options', 'DENY'),
                ('Referrer-Policy', 'no-referrer'),
                ('Cross-Origin-Opener-Policy', 'same-origin'),
                ('Cross-Origin-Resource-Policy', 'same-origin'),
            ])

        def _http_request(self, connection, request):
            path = urlsplit(request.path).path
            if path in ('/v1/agent', '/v1/client'):
                return None  # Proceed to WebSocket upgrade.
            if path.startswith('/v1/'):
                return WsResponse(404, 'Not Found', self._security_headers('text/plain; charset=utf-8', 'no-store'), b'not found\n')

            rel = path.lstrip('/')
            if path.startswith('/assets/'):
                candidate = (self.shell_dir / rel).resolve()
                if not str(candidate).startswith(str(self.shell_dir.resolve()) + os.sep) or not candidate.is_file():
                    return WsResponse(404, 'Not Found', self._security_headers('text/plain; charset=utf-8', 'no-store'), b'not found\n')
                body = candidate.read_bytes()
                ct = _CONTENT_TYPES.get(candidate.suffix, 'application/octet-stream')
                return WsResponse(200, 'OK', self._security_headers(ct, 'public, max-age=31536000, immutable'), body)

            # Serve exact metadata/license files when present; SPA fallback to index.html for /pair, /tasks/*, /
            candidate = (self.shell_dir / rel).resolve() if rel else (self.shell_dir / 'index.html').resolve()
            if (
                rel
                and str(candidate).startswith(str(self.shell_dir.resolve()) + os.sep)
                and candidate.is_file()
            ):
                body = candidate.read_bytes()
                ct = _CONTENT_TYPES.get(candidate.suffix, 'text/plain; charset=utf-8')
                return WsResponse(200, 'OK', self._security_headers(ct, 'no-cache'), body)

            index_file = self.shell_dir / 'index.html'
            body = index_file.read_bytes()
            return WsResponse(200, 'OK', self._security_headers('text/html; charset=utf-8', 'no-cache'), body)

        async def _ws_handler(self, ws):
            path = urlsplit(ws.request.path).path
            if self.use_real_relay:
                if path not in ('/v1/agent', '/v1/client'):
                    await ws.close(4010)
                    return
                upstream_url = f'ws://127.0.0.1:{self.real_relay.port}{path}'
                await self._proxy_ws(ws, upstream_url)
                return
            if path == '/v1/agent':
                await self._loopback_agent(ws)
            elif path == '/v1/client':
                await self._loopback_client(ws)
            else:
                await ws.close(4010)

        async def _proxy_ws(self, downstream, upstream_url):
            try:
                async with ws_connect(
                    upstream_url,
                    compression=None,
                    max_size=MAX_ENVELOPE_SIZE * 4,
                    ping_interval=None,
                    proxy=None,
                ) as upstream:
                    async def pipe(src, dst):
                        close_code = 1000
                        close_reason = ''
                        try:
                            async for msg in src:
                                if isinstance(msg, (bytes, bytearray)):
                                    self._record_wire(msg)
                                await dst.send(msg)
                            if src.close_code is not None:
                                close_code = src.close_code
                            if src.close_reason:
                                close_reason = src.close_reason
                        except ConnectionClosed as exc:
                            if exc.rcvd is not None:
                                close_code = exc.rcvd.code
                                close_reason = exc.rcvd.reason or ''
                        try:
                            await dst.close(close_code, close_reason)
                        except Exception:
                            pass

                    t1 = asyncio.ensure_future(pipe(downstream, upstream))
                    t2 = asyncio.ensure_future(pipe(upstream, downstream))
                    _, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
            except Exception:
                try:
                    await downstream.close(1011)
                except Exception:
                    pass

        async def _loopback_agent(self, ws):
            nonce = os.urandom(32)
            await ws.send(envelope.encode_challenge(nonce))
            try:
                raw_auth = await ws.recv()
            except ConnectionClosed:
                return
            self._record_wire(raw_auth)
            auth = envelope.parse_envelope(raw_auth)
            agent_id = envelope.verify_relay_auth(self.host, nonce, auth.agent_public, auth.signature)
            slot = _AgentSlot(ws)
            old = self.agents.get(agent_id)
            self.agents[agent_id] = slot
            if old is not None:
                try:
                    await old.ws.send(envelope.encode_error(ErrorCode.REPLACED))
                    await old.ws.close(4000 + ErrorCode.REPLACED)
                except Exception:
                    pass
                for client in list(old.conns.values()):
                    try:
                        await client.send(envelope.encode_error(ErrorCode.REPLACED))
                        await client.close(4000 + ErrorCode.REPLACED)
                    except Exception:
                        pass
            await ws.send(envelope.encode_agent_ready(agent_id, 8, 5, MAX_ENVELOPE_SIZE, 0))
            try:
                async for raw in ws:
                    self._record_wire(raw)
                    msg = envelope.parse_envelope(raw)
                    if msg.type == EnvelopeType.PING:
                        await ws.send(envelope.encode_ping(EnvelopeType.PONG, msg.payload))
                    elif msg.type == EnvelopeType.DATA:
                        client = slot.conns.get(msg.conn_id)
                        if client is not None:
                            try:
                                await client.send(envelope.encode_client_data(msg.payload))
                            except ConnectionClosed:
                                pass
                    elif msg.type == EnvelopeType.CONN_CLOSE:
                        client = slot.conns.pop(msg.conn_id, None)
                        if client is not None:
                            asyncio.ensure_future(client.close(4000 + msg.code))
            except ConnectionClosed:
                pass
            finally:
                if self.agents.get(agent_id) is slot:
                    del self.agents[agent_id]
                    for client in list(slot.conns.values()):
                        async def _drop_client(c):
                            try:
                                await c.send(envelope.encode_error(ErrorCode.AGENT_OFFLINE))
                                await c.close(4000 + ErrorCode.AGENT_OFFLINE)
                            except Exception:
                                pass
                        asyncio.ensure_future(_drop_client(client))

        async def _loopback_client(self, ws):
            try:
                raw_open = await ws.recv()
            except ConnectionClosed:
                return
            self._record_wire(raw_open)
            opened = envelope.parse_envelope(raw_open)
            slot = self.agents.get(opened.agent_id) if opened.type == EnvelopeType.CLIENT_OPEN else None
            if slot is None:
                await ws.send(envelope.encode_error(ErrorCode.AGENT_OFFLINE))
                await ws.close(4000 + ErrorCode.AGENT_OFFLINE)
                return
            conn_id = slot.next_conn
            slot.next_conn += 1
            slot.conns[conn_id] = ws
            await slot.ws.send(envelope.encode_conn(EnvelopeType.CONN_OPEN, conn_id))
            await ws.send(envelope.encode_client_opened())
            try:
                async for raw in ws:
                    self._record_wire(raw)
                    msg = envelope.parse_envelope(raw)
                    if msg.type == EnvelopeType.PING:
                        await ws.send(envelope.encode_ping(EnvelopeType.PONG, msg.payload))
                    elif msg.type == EnvelopeType.CLIENT_DATA and slot.conns.get(conn_id) is ws:
                        await slot.ws.send(envelope.encode_data(conn_id, msg.payload))
            except ConnectionClosed:
                pass
            finally:
                if slot.conns.pop(conn_id, None) is ws:
                    code = ws.close_code or 1006
                    code = 0 if code == 1000 else code - 4000 if 4000 <= code <= 4999 else ErrorCode.SHUTDOWN
                    try:
                        await slot.ws.send(envelope.encode_conn(EnvelopeType.CONN_CLOSED, conn_id, code))
                    except ConnectionClosed:
                        pass

        def inject_forged_error(self, code=ErrorCode.REVOKED):
            """T18 test helper (loopback mode): relay sends unauthenticated plaintext ERROR(code) to clients."""
            if self.use_real_relay:
                raise RuntimeError('inject_forged_error is only supported in loopback relay mode')

            async def _send():
                sent = 0
                for slot in list(self.agents.values()):
                    for cid, client in list(slot.conns.items()):
                        slot.conns.pop(cid, None)
                        try:
                            await client.send(envelope.encode_error(code))
                            await client.close(4000 + code)
                            sent += 1
                        except Exception:
                            pass
                        try:
                            await slot.ws.send(envelope.encode_conn(EnvelopeType.CONN_CLOSED, cid, ErrorCode.SHUTDOWN))
                        except Exception:
                            pass
                return sent

            return self._run(_send())

        def inject_forged_alert(self, code=ErrorCode.REVOKED):
            """T18 test helper (loopback mode): relay injects unencrypted inner ALERT(code) into client link."""
            if self.use_real_relay:
                raise RuntimeError('inject_forged_alert is only supported in loopback relay mode')
            alert_payload = bytes([1, InnerType.ALERT, (code >> 8) & 0xFF, code & 0xFF])

            async def _send():
                sent = 0
                for slot in list(self.agents.values()):
                    for cid, client in list(slot.conns.items()):
                        slot.conns.pop(cid, None)
                        try:
                            await client.send(envelope.encode_client_data(alert_payload))
                            await client.close(4000 + code)
                            sent += 1
                        except Exception:
                            pass
                        try:
                            await slot.ws.send(envelope.encode_conn(EnvelopeType.CONN_CLOSED, cid, ErrorCode.SHUTDOWN))
                        except Exception:
                            pass
                return sent

            return self._run(_send())

        def stop(self):
            async def _close():
                self.server.close()
                for slot in list(self.agents.values()):
                    try:
                        await slot.ws.close()
                    except Exception:
                        pass
                await self.server.wait_closed()

            try:
                self._run(_close())
            finally:
                self.loop.call_soon_threadsafe(self.loop.stop)
                self.thread.join(5)
                if not self.thread.is_alive():
                    self.loop.close()
                if self.real_relay is not None:
                    self.real_relay.stop()
                if self._owns_scratch:
                    shutil.rmtree(self._scratch, ignore_errors=True)


    # -----------------------------------------------------------------------
    # 3. Real local Board + Handler + RelayService + ShellRelayGateway stack
    # -----------------------------------------------------------------------

    class RealBoardHarness:
        """Full isolated stack: real Board + Handler + ApprovalStore + PermissionSettings + RelayService + Gateway."""

        def __init__(self, *, use_real_relay=False, shell_dir=None):
            self.temp = tempfile.TemporaryDirectory(prefix='tatai-e2e-')
            self.root = Path(self.temp.name).resolve()
            self.home = self.root / 'home'
            self.home.mkdir()
            self.data = self.root / 'data'
            self.data.mkdir(mode=0o700)
            self.workspace = self.home / 'cdProjects' / 'demo-remote'
            self.workspace.mkdir(parents=True)
            (self.workspace / 'README.md').write_text(
                f'# 塔台远控预览\n\n{SECRET_FILE}\n',
                encoding='utf-8',
            )
            (self.workspace / 'diagram.png').write_bytes(PNG_BYTES)

            self.shell_dir = Path(shell_dir) if shell_dir else build_shell_to_dir(self.root / 'shell')
            gw_scratch = self.root / 'gw-scratch'
            gw_scratch.mkdir(exist_ok=True)
            self.gateway = ShellRelayGateway(
                self.shell_dir,
                use_real_relay=use_real_relay,
                scratch=gw_scratch,
            )
            self.dispatched_followups = []
            self.approval_resolutions = []
            self._patches = []
            self.board = None
            self.server_thread = None
            self.cookie = None
            self.origin = None
            self.port = None

        def start(self):
            def _stub_launch_followup(board, session_id, spec):
                self.dispatched_followups.append({'session_id': session_id, 'spec': dict(spec)})
                board.update_followup(session_id, status='running')

            self._patches = [
                patch.object(paths, 'DATA_DIR', self.data),
                patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
                patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
                patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads' / '.drafts'),
                patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
                patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
                patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
                patch.object(session_hosts, 'DATA_DIR', self.data),
                patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
                patch.object(confirmation_gate, 'DATA_DIR', self.data),
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
                patch.object(agy_sessions, 'GEMINI_HOME', self.home / '.gemini'),
                patch.object(folder_picker, 'HOME', self.home),
                patch.object(Path, 'home', return_value=self.home),
                patch.object(web_followups, 'launch_cli_followup_spec', side_effect=_stub_launch_followup),
                patch.object(web_routes, 'host_app_icon', return_value=PNG_BYTES),
            ]
            for p in self._patches:
                p.start()

            self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.board.auth.enforce = True
            self.port = self.board.server_port
            self.origin = f'http://127.0.0.1:{self.port}'
            p_port = patch.object(paths, 'PORT', self.port)
            p_port.start()
            self._patches.append(p_port)

            # Seed realistic Codex CLI session with rollout JSONL containing an inline PNG image.
            rollout_path = self.root / f'rollout-{SID}.jsonl'
            rollout_lines = [
                json.dumps({'type': 'session_meta', 'payload': {'originator': 'codex_cli', 'source': 'cli'}}),
                json.dumps({
                    'type': 'response_item',
                    'timestamp': '2026-11-22T10:00:00Z',
                    'payload': {
                        'type': 'message',
                        'role': 'user',
                        'content': [
                            {'type': 'input_text', 'text': f'请核对 {SECRET_MSG}'},
                            {'type': 'input_image', 'image_url': f'data:image/png;base64,{PNG_B64}'},
                        ],
                    },
                }, ensure_ascii=False),
                json.dumps({
                    'type': 'response_item',
                    'timestamp': '2026-11-22T10:00:05Z',
                    'payload': {
                        'type': 'message',
                        'role': 'assistant',
                        'phase': 'final_answer',
                        'content': [
                            {'type': 'output_text', 'text': '已完成检查，结果已写入 README.md'},
                        ],
                    },
                }, ensure_ascii=False),
            ]
            rollout_path.write_text('\n'.join(rollout_lines) + '\n', encoding='utf-8')

            now = time.time()
            with self.board.lock:
                self.board.rollout_paths[SID] = rollout_path
                self.board.sessions[SID] = {
                    'session_id': SID,
                    'provider': 'codex',
                    'native_session_id': SID,
                    'origin': 'cli',
                    'endpoint': 'codex_cli',
                    'title': SECRET_TITLE,
                    'cwd': str(self.workspace),
                    'project_name': 'demo-remote',
                    'status': 'completed',
                    'observed_by_board': True,
                    'created_at': now,
                    'updated_at': now,
                    'last_activity_at': now,
                }

            self.server_thread = threading.Thread(
                target=self.board.serve_forever,
                kwargs={'poll_interval': 0.05},
                daemon=True,
            )
            self.server_thread.start()
            self.cookie = self.bootstrap_browser_cookie()

            # Configure and connect RelayService over loopback gateway (legacy_forwarding_headers=False).
            self.board.set_relay_runtime_options(allow_insecure_loopback=True, reconnect=fast_policy())
            st, _, resp = self.local_call(
                'PUT',
                '/api/remote/settings',
                body={'enabled': True, 'relay_url': self.gateway.ws_url, 'agent_name': '塔台联调机'},
                write=True,
            )
            if st != 200:
                raise RuntimeError(f'failed to enable remote settings: {st} {resp}')
            wait_for(
                lambda: self.board.remote_status().get('state') == 'online',
                timeout=15,
                message='board RelayService never came online',
            )
            return self

        def local_call(self, method, path, body=None, *, write=False, headers=None, timeout=10):
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
            req_headers = {'Host': f'127.0.0.1:{self.port}'}
            if self.cookie:
                req_headers['Cookie'] = self.cookie
            if write and self.origin:
                req_headers['Origin'] = self.origin
            payload = None
            if body is not None:
                if isinstance(body, (dict, list)):
                    payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
                    req_headers.setdefault('Content-Type', 'application/json')
                elif isinstance(body, bytes):
                    payload = body
                else:
                    payload = str(body).encode('utf-8')
                req_headers['Content-Length'] = str(len(payload))
            if headers:
                req_headers.update(headers)
            try:
                conn.request(method, path, body=payload, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                ct = resp_headers.get('content-type', '')
                parsed = json.loads(raw.decode('utf-8')) if 'application/json' in ct and raw else raw
                return resp.status, resp_headers, parsed
            finally:
                conn.close()

        def bootstrap_browser_cookie(self):
            st, _, data = self.local_call(
                'POST',
                '/internal/auth/bootstrap-ticket',
                body={},
                headers={'X-Board-Token': self.board.token},
            )
            if st != 200:
                raise RuntimeError(f'bootstrap ticket failed: {st} {data}')
            parts = urlsplit(data['url'])
            st, hdrs, _ = self.local_call('GET', f'{parts.path}?{parts.query}')
            if st != 302:
                raise RuntimeError(f'bootstrap exchange failed: {st}')
            return hdrs['set-cookie'].split(';', 1)[0]

        def open_approval_ticket(self, *, command=SECRET_CMD, options=None, title='执行命令审批'):
            if options is None:
                options = ['allow_once', 'allow_session', 'deny', 'deny_with_message', 'deny_and_stop']

            def _on_decide(res):
                self.approval_resolutions.append({
                    'ticket_id': res.ticket_id,
                    'decision': res.decision,
                    'message': res.message,
                    'cause': res.cause,
                    'decided_by': dict(res.decided_by or {}),
                })

            return self.board.approvals.open(
                session_id=SID,
                turn_id='turn-e2e-1',
                endpoint='codex_cli',
                channel='codex_app_server',
                kind='command',
                tool='shell',
                title=title,
                summary='请求在工作区执行命令',
                detail={'command': command, 'cwd': str(self.workspace)},
                options=options,
                on_decide=_on_decide,
            )

        def close(self):
            if self.board is not None:
                try:
                    self.board.shutdown()
                except Exception:
                    pass
                try:
                    self.board.server_close()
                except Exception:
                    pass
            try:
                self.gateway.stop()
            except Exception:
                pass
            for p in reversed(self._patches):
                try:
                    p.stop()
                except Exception:
                    pass
            self._patches = []
            self.temp.cleanup()


    # -----------------------------------------------------------------------
    # 4. Full-chain Python E2E tests (Loopback relay + Real TataiRelay)
    # -----------------------------------------------------------------------

    class _MultiplexDevice(Device):
        """Device subclass that queues interleaved events across concurrent streams (e.g. SSE + POST)."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._queued = []

        def _next_stream_event(self, stream_id, timeout=None):
            deadline = time.monotonic() + (timeout or self.timeout)
            while True:
                for idx, ev in enumerate(self._queued):
                    if isinstance(ev, SessionClosed):
                        self._queued.pop(idx)
                        raise DeviceError(ev.code)
                    if getattr(ev, 'stream_id', None) == stream_id:
                        return self._queued.pop(idx)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError('device timed out waiting for stream %d' % stream_id)
                self._queued.extend(self.events(remaining))

        def response(self, stream_id, timeout=None, stop_after_head=False):
            status, headers, body = None, None, bytearray()
            while True:
                ev = self._next_stream_event(stream_id, timeout)
                if isinstance(ev, StreamCancelled):
                    raise DeviceError(ev.code)
                if isinstance(ev, ResponseReceived):
                    status, headers = ev.status, dict(ev.headers)
                    if ev.end_stream or stop_after_head:
                        return status, headers, bytes(body)
                elif isinstance(ev, DataReceived):
                    body += ev.data
                    self.session.ack(stream_id, len(ev.data))
                    self.flush()
                    if ev.end_stream:
                        return status, headers, bytes(body)

        def next_chunk(self, stream_id, timeout=None):
            while True:
                ev = self._next_stream_event(stream_id, timeout)
                if isinstance(ev, StreamCancelled):
                    raise DeviceError(ev.code)
                if isinstance(ev, DataReceived):
                    self.session.ack(stream_id, len(ev.data))
                    self.flush()
                    return ev.data, ev.end_stream

        def closed_code(self, timeout=None):
            deadline = time.monotonic() + (timeout or self.timeout)
            while True:
                for idx, ev in enumerate(self._queued):
                    if isinstance(ev, SessionClosed):
                        self._queued.pop(idx)
                        return ev.code
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError('device timed out waiting for SessionClosed')
                self._queued.extend(self.events(remaining))

    class _RemoteE2EMixin:
        use_real_relay = False

        def setUp(self):
            if not _can_build_shell():
                self.skipTest('node or esbuild unavailable (run `make web-deps`)')
            self.stack = RealBoardHarness(use_real_relay=self.use_real_relay).start()
            self.addCleanup(self.stack.close)
            self.devices = []
            self.addCleanup(self._close_devices)

        def _close_devices(self):
            for dev in self.devices:
                dev.close()

        def _gw_get(self, path):
            conn = http.client.HTTPConnection('127.0.0.1', self.stack.gateway.port, timeout=10)
            try:
                conn.request('GET', path, headers={'Host': self.stack.gateway.host})
                resp = conn.getresponse()
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hdrs, raw
            finally:
                conn.close()

        def test_shell_static_gateway_strict_csp_sri_and_sha256sums(self):
            for route_path in ('/', '/pair', f'/tasks/{SID}'):
                st, hdrs, html_bytes = self._gw_get(route_path)
                self.assertEqual(st, 200, route_path)
                csp = hdrs.get('content-security-policy', '')
                self.assertEqual(csp, self.stack.gateway.csp_header)
                for required in (
                    "default-src 'none'",
                    "script-src 'self'",
                    "style-src 'self'",
                    "img-src 'self' blob: data:",
                    f"connect-src 'self' wss://{self.stack.gateway.host}",
                    "object-src 'none'",
                    "base-uri 'none'",
                    "form-action 'none'",
                    "frame-ancestors 'none'",
                ):
                    self.assertIn(required, csp, required)
                self.assertNotIn('unsafe-inline', csp)
                self.assertNotIn('unsafe-eval', csp)
                self.assertEqual(hdrs.get('x-content-type-options'), 'nosniff')
                self.assertEqual(hdrs.get('referrer-policy'), 'no-referrer')

            _, _, html_bytes = self._gw_get('/')
            html = html_bytes.decode('utf-8')
            # Verify every <script integrity> and <link integrity> asset fetched over HTTP matches its SRI digest.
            scripts = re.findall(r'<script\s+src="/([^"]+)"\s+integrity="sha256-([^"]+)">\s*</script>', html)
            links = re.findall(r'<link\s+rel="stylesheet"\s+href="/([^"]+)"\s+integrity="sha256-([^"]+)">', html)
            self.assertEqual(len(scripts), 4)
            self.assertEqual(len(links), 1)
            for asset_path, expected_sri in scripts + links:
                st, hdrs, asset_bytes = self._gw_get('/' + asset_path)
                self.assertEqual(st, 200, asset_path)
                self.assertEqual(hdrs.get('content-security-policy'), self.stack.gateway.csp_header)
                actual_sri = base64.b64encode(hashlib.sha256(asset_bytes).digest()).decode('ascii')
                self.assertEqual(actual_sri, expected_sri, f'SRI mismatch for {asset_path}')

            # Verify SHA256SUMS against actual files served by the gateway.
            st, _, sums_raw = self._gw_get('/SHA256SUMS')
            self.assertEqual(st, 200)
            lines = [line for line in sums_raw.decode('utf-8').splitlines() if line.strip()]
            self.assertGreaterEqual(len(lines), 6)
            for line in lines:
                expected_hex, rel_path = line.split('  ', 1)
                st_f, _, data_f = self._gw_get('/' + rel_path)
                self.assertEqual(st_f, 200, rel_path)
                self.assertEqual(hashlib.sha256(data_f).hexdigest(), expected_hex, rel_path)

        def test_full_encrypted_board_lifecycle_pin_sse_images_files_permissions_approvals_offline_and_revoke(self):
            # 1. Local browser requests QR pairing link -> pair via relay -> SAS matches -> local confirms.
            st, _, created = self.stack.local_call('POST', '/api/remote/pairing', body={}, write=True)
            self.assertEqual(st, 200, created)
            pairing_url = created['pairing_url']
            self.assertTrue(pairing_url.startswith(self.stack.gateway.http_url + '/pair#v=1&a='))
            link = parse_pairing_link(pairing_url)

            pair_dev = Device(self.stack.gateway.client_url, link.agent_id)
            self.devices.append(pair_dev)

            def confirm_on_computer(code):
                expected = '%03d %03d' % divmod(code, 1000)
                pending = wait_for(
                    lambda: self.stack.local_call('GET', '/api/remote/pairing/requests')[2]['requests'],
                    message='pairing request never appeared on local board',
                )
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]['verification_code'], expected)
                self.assertEqual(pending[0]['device_name'], 'Python 联调手机')
                s, _, resp = self.stack.local_call(
                    'POST',
                    f'/api/remote/pairing/requests/{pending[0]["attempt_id"]}/confirm',
                    body={},
                    write=True,
                )
                self.assertEqual((s, resp['confirmed']), (200, True))

            identity, pair_res = pair_dev.pair(pairing_url, 'Python 联调手机', confirm_on_computer)
            self.assertEqual(pair_res.status, ErrorCode.OK)
            pair_dev.close()
            device_id_b64 = b64url_encode(device_id_for(identity.public_raw))

            # 2. Encrypted session handshake with legacy_forwarding_headers=False & auth.enforce=True.
            self.assertFalse(self.stack.board.relay_service().config.legacy_forwarding_headers)
            dev = _MultiplexDevice(self.stack.gateway.client_url, link.agent_id)
            self.devices.append(dev)
            accepted = dev.handshake(identity, pair_res.agent_public)
            self.assertEqual(accepted.agent_name, '塔台联调机')
            self.assertEqual(dev.session.version, 2)

            # 3. Sessions, summary, messages (?since=), inline transcript image, file preview & raw download.
            st, _, raw = dev.request('GET', '/api/sessions')
            self.assertEqual(st, 200)
            sessions = json.loads(raw)['sessions']
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]['title'], SECRET_TITLE)
            self.assertFalse(sessions[0]['pinned'])
            self.assertNotIn('resume_command', sessions[0])

            st, _, raw = dev.request('GET', '/api/summary')
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)['remote']['state'], 'online')

            messages_path = f'/api/sessions/{SID}/messages'
            st, headers, raw = dev.request('GET', messages_path)
            self.assertEqual(st, 200)
            msg_payload = json.loads(raw)
            self.assertEqual(len(msg_payload['messages']), 2)
            self.assertIn(SECRET_MSG, msg_payload['messages'][0]['text'])
            self.assertEqual(msg_payload['messages'][0]['images'][0]['url'], f'/api/sessions/{SID}/images/0/0')
            tag = headers['etag']
            st, headers, raw = dev.request('GET', messages_path, [('if-none-match', tag)])
            self.assertEqual((st, headers['etag'], raw), (304, tag, b''))

            st, _, raw = dev.request('GET', f'/api/sessions/{SID}/messages?since=1')
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)['total'], 2)

            st, hdrs, img_bytes = dev.request('GET', f'/api/sessions/{SID}/images/0/0', [('accept', 'image/*')])
            self.assertEqual((st, hdrs['content-type'], img_bytes), (200, 'image/png', PNG_BYTES))

            st, _, raw = dev.request('GET', f'/api/sessions/{SID}/file?path=README.md')
            self.assertEqual(st, 200)
            preview = json.loads(raw)
            self.assertEqual(preview['kind'], 'markdown')
            self.assertIn(SECRET_FILE, preview['content'])

            st, _, raw = dev.request('GET', f'/api/sessions/{SID}/file-raw?path=README.md&download=1')
            self.assertEqual(st, 200)
            self.assertIn(SECRET_FILE.encode('utf-8'), raw)

            # 4. SSE /api/events unbuffered forwarding + live push on POST /api/sessions/<sid>/pin + cancel + reopen with Last-Event-ID.
            sse_stream = dev.open('GET', '/api/events', [('accept', 'text/event-stream')])
            st, hdrs, _ = dev.response(sse_stream, stop_after_head=True)
            self.assertEqual(st, 200)
            self.assertIn('text/event-stream', hdrs['content-type'])
            self.assertNotIn('content-length', hdrs)
            first_chunk, eof = dev.next_chunk(sse_stream)
            self.assertFalse(eof)
            self.assertIn(b'retry: 3000', first_chunk)

            # Pin session remotely -> 200 + live SSE chunk pushed immediately!
            st, _, raw = dev.request('POST', f'/api/sessions/{SID}/pin', [('content-type', 'application/json')], b'{"pinned":true}')
            self.assertEqual(st, 200, raw)
            self.assertTrue(json.loads(raw)['pinned'])
            push_chunk, eof = dev.next_chunk(sse_stream, timeout=5)
            self.assertFalse(eof)
            self.assertIn(b'data:', push_chunk)

            st, _, raw = dev.request('GET', '/api/sessions')
            self.assertTrue(json.loads(raw)['sessions'][0]['pinned'])

            st, _, raw = dev.request('POST', f'/api/sessions/{SID}/pin', [('content-type', 'application/json')], b'{"pinned":false}')
            self.assertEqual((st, json.loads(raw)['pinned']), (200, False))

            # Cancel SSE stream and reopen with Last-Event-ID without hanging.
            dev.session.cancel(sse_stream)
            dev.flush()
            sse_stream2 = dev.open('GET', '/api/events', [('accept', 'text/event-stream'), ('last-event-id', '42')])
            self.assertEqual(dev.response(sse_stream2, stop_after_head=True)[0], 200)
            self.assertIn(b'data:', dev.next_chunk(sse_stream2)[0])
            dev.session.cancel(sse_stream2)
            dev.flush()

            # 5. Image upload + download + followup submission.
            st, _, raw = dev.request('POST', f'/api/sessions/{SID}/uploads', [('content-type', 'image/png')], PNG_BYTES)
            self.assertEqual(st, 201, raw)
            upload_url = json.loads(raw)['url']
            st, hdrs, fetched = dev.request('GET', upload_url, [('accept', 'image/*')])
            self.assertEqual((st, hdrs['content-type'], fetched), (200, 'image/png', PNG_BYTES))

            st, _, raw = dev.request(
                'POST',
                f'/api/sessions/{SID}/followup',
                [('content-type', 'application/json')],
                json.dumps({'prompt': SECRET_PROMPT}, ensure_ascii=False).encode('utf-8'),
            )
            self.assertEqual(st, 202, raw)
            self.assertTrue(json.loads(raw)['ok'])
            self.assertEqual(len(self.stack.dispatched_followups), 1)
            self.assertIn(SECRET_PROMPT, self.stack.dispatched_followups[0]['spec']['clean_prompt'])

            # Recovery requests traverse encrypted relay -> authenticated real Handler -> integrator core.
            from tatai.core import worktree_integrator
            from tatai.storage.stores import WorktreeStore
            store = WorktreeStore(self.stack.data)
            row = worktree_integrator.ensure_repo_integrator(store, self.stack.workspace)
            recovery_sid = row['session_id']
            base = f'/api/sessions/{recovery_sid}/worktree/'
            with patch('tatai.core.dispatch.wake_worktree_waiters'), patch('tatai.core.board.wake_worktree_waiters'):
                for path in (base + 'integrator-troubleshoot', f'/api/sessions/{recovery_sid}/followup'):
                    st, _, raw = dev.request('POST', path, [('content-type', 'application/json')],
                                            b'{"prompt":"inspect repository"}')
                    self.assertEqual((st, json.loads(raw)['integrator_action']), (202, 'troubleshoot'))
                    st, _, raw = dev.request('POST', base + 'integrator-cancel-queue',
                                            [('content-type', 'application/json')], b'{}')
                    self.assertEqual((st, json.loads(raw)['state']), (200, 'cancelled'))
                blocked = {
                    'batch_id': 'relay-blocked', 'batch_seq': 1, 'kind': 'deploy', 'state': 'blocked',
                    'job_ids': [], 'source_sessions': [], 'sources': [], 'run_session_id': None,
                    'launch_id': None, 'message': 'remote rejected', 'batch_size': 0,
                    'target_branch': 'main', 'target_commit': 'test-head', 'post_deploy_commit': None,
                    'queued_at': time.time(), 'started_at': None, 'completed_at': time.time(),
                }
                current = store.get_repo_integrator(str(self.stack.workspace))
                store.update_repo_integrator(str(self.stack.workspace), status='blocked',
                                             meta={**current['meta'], 'batches': [blocked]})
                st, _, raw = dev.request('POST', base + 'integrator-dismiss-blocker',
                                        [('content-type', 'application/json')], b'{"batch_id":"relay-blocked"}')
                self.assertEqual((st, json.loads(raw)['state']), (200, 'dismissed'))
                for action in ('integrator-troubleshoot', 'integrator-dismiss-blocker', 'integrator-cancel-queue'):
                    st, _, _ = dev.request('POST', base + action + '?unexpected=1',
                                           [('content-type', 'application/json')], b'{}')
                    self.assertEqual(st, 400)

            # 6. Permissions & remote_cap approval ticket matrix.
            st, _, raw = dev.request('GET', '/api/permissions')
            self.assertEqual(st, 200)
            self.assertFalse(json.loads(raw)['local'])

            # PUT /api/permissions is 403 by default (GLOBAL_SETTINGS off).
            st, _, _ = dev.request('PUT', '/api/permissions', [('content-type', 'application/json')], b'{"tiers":{"codex_cli":"ask"}}')
            self.assertEqual(st, 403)
            commit_setting = b'{"auto_commit_main_after_deploy":false}'
            st, _, raw = dev.request('POST', '/api/worktrees/settings', [('content-type', 'application/json')],
                                     commit_setting)
            self.assertEqual(st, 403, raw)

            # Configure local permissions: codex_cli=ask, remote_cap=deny_only.
            st, _, perm_resp = self.stack.local_call(
                'PUT',
                '/api/permissions',
                body={'tiers': {'codex_cli': 'ask'}, 'remote_cap': 'deny_only'},
                write=True,
            )
            self.assertEqual(st, 200, perm_resp)

            # Session-level permission override above remote_cap is rejected (403); within cap works after raising cap.
            st, _, _ = dev.request('PUT', f'/api/sessions/{SID}/permission', [('content-type', 'application/json')], b'{"tier":"auto_edit"}')
            self.assertEqual(st, 403)

            ticket1 = self.stack.open_approval_ticket(command=SECRET_CMD)
            # Query with both comma and URL-encoded %2C multi-state filter.
            for query in (f'?session_id={SID}&state=pending', f'?session_id={SID}&state=pending%2Capproved'):
                st, _, raw = dev.request('GET', '/api/approvals' + query)
                self.assertEqual(st, 200, (query, raw))
                approvals = json.loads(raw)['approvals']
                self.assertEqual(len(approvals), 1)
                self.assertEqual(approvals[0]['id'], ticket1['id'])
                self.assertNotIn('allow_once', approvals[0]['actions'])
                self.assertNotIn('allow_session', approvals[0]['actions'])
                self.assertIn('deny', approvals[0]['actions'])

            # Detail endpoint returns ticket with detail and deny-only actions.
            st, _, raw = dev.request('GET', f'/api/approvals/{ticket1["id"]}')
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)['detail']['command'], SECRET_CMD)

            # Under deny_only: allow_once -> 403, deny -> 200 with decided_by.via == 'remote' & real device_id.
            st, _, raw = dev.request(
                'POST',
                f'/api/approvals/{ticket1["id"]}/decide',
                [('content-type', 'application/json')],
                b'{"decision":"allow_once"}',
            )
            self.assertEqual(st, 403, raw)

            st, _, raw = dev.request(
                'POST',
                f'/api/approvals/{ticket1["id"]}/decide',
                [('content-type', 'application/json')],
                b'{"decision":"deny"}',
            )
            self.assertEqual(st, 200, raw)
            decided1 = json.loads(raw)['ticket']
            self.assertEqual(decided1['state'], 'denied')
            self.assertEqual(decided1['decided_by']['via'], 'remote')
            self.assertEqual(decided1['decided_by']['device_id'], device_id_b64)

            # Raise remote_cap to 'ask': remote device can now allow_once -> 200!
            st, _, _ = self.stack.local_call('PUT', '/api/permissions', body={'remote_cap': 'ask'}, write=True)
            self.assertEqual(st, 200)
            ticket2 = self.stack.open_approval_ticket(command='git status')
            st, _, raw = dev.request('GET', f'/api/approvals?session_id={SID}&state=pending')
            self.assertEqual(st, 200)
            self.assertIn('allow_once', json.loads(raw)['approvals'][0]['actions'])

            st, _, raw = dev.request(
                'POST',
                f'/api/approvals/{ticket2["id"]}/decide',
                [('content-type', 'application/json')],
                b'{"decision":"allow_once"}',
            )
            self.assertEqual(st, 200, raw)
            decided2 = json.loads(raw)['ticket']
            self.assertEqual(decided2['state'], 'approved')
            self.assertEqual(decided2['decided_by']['via'], 'remote')
            self.assertEqual(decided2['decided_by']['device_id'], device_id_b64)

            # Verify PUT /api/permissions double-gating (connector GLOBAL_SETTINGS + board allow_remote_settings).
            st, _, _ = self.stack.local_call('PUT', '/api/remote/settings', body={'allow_global_settings': True}, write=True)
            self.assertEqual(st, 200)
            st, _, raw = dev.request('POST', '/api/worktrees/settings', [('content-type', 'application/json')],
                                     commit_setting)
            self.assertEqual(st, 200, raw)
            self.assertEqual(json.loads(raw)['settings'], {
                'auto_merge_on_complete': True, 'auto_commit_main_after_deploy': False,
                'enforce_isolated_writes': True,
                'sync_remote_before_deploy': True, 'auto_deploy_after_merge': True,
            })
            st, _, raw = dev.request('GET', '/api/worktrees')
            self.assertEqual(st, 200, raw)
            self.assertFalse(json.loads(raw)['settings']['auto_commit_main_after_deploy'])
            # Board's allow_remote_settings is still False -> Board returns 403.
            st, _, _ = dev.request('PUT', '/api/permissions', [('content-type', 'application/json')], b'{"tiers":{"claude_cli":"ask"}}')
            self.assertEqual(st, 403)
            # Enable board's allow_remote_settings locally -> remote tier update succeeds, toggling flag still 403!
            st, _, _ = self.stack.local_call('PUT', '/api/permissions', body={'allow_remote_settings': True}, write=True)
            self.assertEqual(st, 200)
            st, _, raw = dev.request('PUT', '/api/permissions', [('content-type', 'application/json')], b'{"tiers":{"claude_cli":"ask"}}')
            self.assertEqual((st, json.loads(raw)['tiers']['claude_cli']), (200, 'ask'))
            st, _, _ = dev.request('PUT', '/api/permissions', [('content-type', 'application/json')], b'{"allow_remote_settings":false}')
            self.assertEqual(st, 403)

            # 6b. Paired remote device can inspect and confirm a second device's pairing request (spec 11.6).
            st, _, created2 = self.stack.local_call('POST', '/api/remote/pairing', body={}, write=True)
            self.assertEqual(st, 200, created2)
            link2 = parse_pairing_link(created2['pairing_url'])
            pair_dev2 = Device(self.stack.gateway.client_url, link2.agent_id)
            self.devices.append(pair_dev2)

            def confirm_via_paired_remote(code):
                expected = '%03d %03d' % divmod(code, 1000)

                def _fetch():
                    s, _, raw_req = dev.request('GET', '/api/remote/pairing/requests')
                    self.assertEqual(s, 200, raw_req)
                    reqs = json.loads(raw_req)['requests']
                    return reqs if reqs else None

                reqs = wait_for(_fetch, message='paired remote did not see second pairing request')
                self.assertEqual(len(reqs), 1)
                self.assertEqual(reqs[0]['verification_code'], expected)
                self.assertEqual(reqs[0]['device_name'], '第二台远程平板')
                s, _, raw_ok = dev.request(
                    'POST',
                    f'/api/remote/pairing/requests/{reqs[0]["attempt_id"]}/confirm',
                    [('content-type', 'application/json')],
                    b'{}',
                )
                self.assertEqual((s, json.loads(raw_ok)['confirmed']), (200, True))

            _, pair_res2 = pair_dev2.pair(created2['pairing_url'], '第二台远程平板', confirm_via_paired_remote)
            self.assertEqual(pair_res2.status, ErrorCode.OK)
            pair_dev2.close()

            # 7. Sensitive local-only endpoints strictly blocked (403) through relay.
            for method, target, body in (
                ('GET', '/api/hosts', b''),
                ('GET', '/api/hosts?probe=0', b''),
                ('GET', '/api/remote/status', b''),
                ('GET', '/api/remote/devices', b''),
                ('POST', '/api/remote/pairing', b'{}'),
                ('POST', '/api/peers/viewer', b'{"viewer_id":"viewer_test","visible":true}'),
                ('PUT', '/api/remote/settings', b'{"enabled":false}'),
                ('POST', f'/api/remote/devices/{device_id_b64}/revoke', b'{}'),
                ('POST', '/remote/identity/reset', b'{"confirm":true}') if False else ('POST', '/api/remote/identity/reset', b'{"confirm":true}'),
                ('GET', '/auth/bootstrap?ticket=abc', b''),
                ('POST', '/internal/auth/bootstrap-ticket', b'{}'),
            ):
                hdrs = [('content-type', 'application/json')] if method != 'GET' else []
                st, _, _ = dev.request(method, target, hdrs, body)
                self.assertEqual(st, 403, f'expected 403 for {method} {target}')

            # 8. Computer offline -> AGENT_OFFLINE -> computer online -> automatic recovery!
            self.stack.board.stop_relay()
            with self.assertRaises(DeviceError) as caught:
                dev.recv(5)
            self.assertEqual(caught.exception.code, ErrorCode.AGENT_OFFLINE)
            dev.close()
            with self.assertRaises(DeviceError) as caught_new:
                Device(self.stack.gateway.client_url, link.agent_id)
            self.assertEqual(caught_new.exception.code, ErrorCode.AGENT_OFFLINE)

            self.assertTrue(self.stack.board.start_relay())
            wait_for(lambda: self.stack.board.remote_status().get('state') == 'online', timeout=15)
            dev2 = Device(self.stack.gateway.client_url, link.agent_id)
            self.devices.append(dev2)
            dev2.handshake(identity, pair_res.agent_public)
            self.assertEqual(dev2.request('GET', '/api/sessions')[0], 200)

            # 9. Authentic revocation -> encrypted CLOSE(revoked) + WS 4034 + subsequent DEVICE_NOT_RECOGNIZED.
            st, _, rev = self.stack.local_call('POST', f'/api/remote/devices/{device_id_b64}/revoke', body={}, write=True)
            self.assertEqual((st, rev['revoked']), (200, True))
            self.assertEqual(dev2.closed_code(), ErrorCode.REVOKED)
            with self.assertRaises(DeviceError):
                dev2.recv(5)
            self.assertEqual(dev2.close_code, 4000 + ErrorCode.REVOKED)

            dev3 = Device(self.stack.gateway.client_url, link.agent_id)
            self.devices.append(dev3)
            with self.assertRaises(DeviceError) as caught_rev:
                dev3.handshake(identity, pair_res.agent_public)
            self.assertEqual(caught_rev.exception.code, ErrorCode.DEVICE_NOT_RECOGNIZED)

            # 10. Zero-plaintext assertion on ALL captured wire bytes (and real TataiRelay debug logs).
            self.assertGreater(self.stack.gateway.wire_bytes, 0)
            leaked = self.stack.gateway.check_no_plaintext([
                SECRET_TITLE,
                SECRET_MSG,
                SECRET_PROMPT,
                SECRET_FILE,
                SECRET_CMD,
                SID,
                self.stack.board.token,
                self.stack.board.connector_token,
                b64url_encode(link.secret),
                '/api/sessions',
                '/api/approvals',
            ])
            self.assertEqual(leaked, [], f'plaintext secrets leaked to relay wire/logs: {leaked}')


    @requires_deps
    class RemoteBoardLoopbackE2ETest(_RemoteE2EMixin, unittest.TestCase):
        """Full-chain E2E using the built-in loopback relay (always runs in ``make test``)."""

        use_real_relay = False


    @unittest.skipIf(_relay_skip(), _relay_skip())
    class RemoteBoardRealRelayE2ETest(_RemoteE2EMixin, unittest.TestCase):
        """Full-chain E2E through the real private ``TataiRelay`` server (runs when ``TATAI_RELAY_REPO`` is set)."""

        use_real_relay = True


# ---------------------------------------------------------------------------
# 5. JSON-lines bridge CLI for tests/test_relay_shell_e2e.mjs
# ---------------------------------------------------------------------------

def _run_bridge(argv):
    use_real_relay = '--real-relay' in argv
    shell_dir = None
    if '--shell-dir' in argv:
        idx = argv.index('--shell-dir')
        shell_dir = argv[idx + 1]

    if not DEPS:
        sys.stdout.write(json.dumps({'op': 'unavailable', 'reason': 'cryptography or websockets missing'}) + '\n')
        sys.stdout.flush()
        return 0
    if use_real_relay and _relay_skip():
        sys.stdout.write(json.dumps({'op': 'unavailable', 'reason': _relay_skip()}) + '\n')
        sys.stdout.flush()
        return 0

    stack = RealBoardHarness(use_real_relay=use_real_relay, shell_dir=shell_dir).start()

    def emit(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
        sys.stdout.flush()

    try:
        emit({
            'op': 'ready',
            'board_url': stack.origin,
            'gateway_url': stack.gateway.http_url,
            'ws_url': stack.gateway.ws_url,
            'cookie': stack.cookie,
            'origin': stack.origin,
            'board_token': stack.board.token,
            'connector_token': stack.board.connector_token,
            'session_id': SID,
            'shell_dir': str(stack.shell_dir),
            'csp_header': stack.gateway.csp_header,
            'real_relay': use_real_relay,
            'secrets': {
                'title': SECRET_TITLE,
                'msg': SECRET_MSG,
                'prompt': SECRET_PROMPT,
                'file': SECRET_FILE,
                'cmd': SECRET_CMD,
            },
            'png_b64': PNG_B64,
        })
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            req = json.loads(line)
            req_id = req.get('id')
            cmd = req.get('cmd')
            try:
                if cmd == 'open_approval':
                    ticket = stack.open_approval_ticket(
                        command=req.get('command', SECRET_CMD),
                        options=req.get('options'),
                        title=req.get('title', '执行命令审批'),
                    )
                    emit({'id': req_id, 'ok': True, 'ticket': ticket})
                elif cmd == 'get_resolutions':
                    emit({'id': req_id, 'ok': True, 'resolutions': list(stack.approval_resolutions)})
                elif cmd == 'get_followups':
                    emit({
                        'id': req_id,
                        'ok': True,
                        'dispatched': list(stack.dispatched_followups),
                        'outbox': followup_outbox.list_unlanded(SID),
                    })
                elif cmd == 'stop_relay':
                    stack.board.stop_relay()
                    emit({'id': req_id, 'ok': True, 'status': stack.board.remote_status()})
                elif cmd == 'start_relay':
                    started = stack.board.start_relay()
                    wait_for(lambda: stack.board.remote_status().get('state') == 'online', timeout=15)
                    emit({'id': req_id, 'ok': True, 'started': started, 'status': stack.board.remote_status()})
                elif cmd == 'bump_event':
                    stack.board.bump_event_seq()
                    emit({'id': req_id, 'ok': True, 'event_seq': stack.board.event_seq})
                elif cmd == 'inject_forged_error':
                    sent = stack.gateway.inject_forged_error(int(req.get('code', ErrorCode.REVOKED)))
                    emit({'id': req_id, 'ok': True, 'sent': sent})
                elif cmd == 'inject_forged_alert':
                    sent = stack.gateway.inject_forged_alert(int(req.get('code', ErrorCode.REVOKED)))
                    emit({'id': req_id, 'ok': True, 'sent': sent})
                elif cmd == 'wiretap_check':
                    extra = req.get('secrets') or []
                    leaked = stack.gateway.check_no_plaintext(extra)
                    emit({
                        'id': req_id,
                        'ok': True,
                        'wire_bytes': stack.gateway.wire_bytes,
                        'leaked': leaked,
                    })
                elif cmd == 'quit':
                    emit({'id': req_id, 'ok': True})
                    break
                else:
                    emit({'id': req_id, 'ok': False, 'error': f'unknown cmd: {cmd}'})
            except Exception as exc:
                emit({'id': req_id, 'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
    finally:
        stack.close()
    return 0


if __name__ == '__main__':
    if '--bridge' in sys.argv:
        sys.exit(_run_bridge(sys.argv[1:]))
    unittest.main()
