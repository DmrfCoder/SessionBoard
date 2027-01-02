"""The board's HTTP routes: the path patterns, one function per route, and the tables that
Handler.do_GET, do_POST and do_PUT look paths up in.

Each route is one branch of the if/elif chain the do_* method had before (backend split step 3d),
moved verbatim: it takes the handler as `self`, the request path and the match of its test, and
the tables list the branch conditions in the old order, so the first matching route wins as the
first matching branch did."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field, replace
import faulthandler
import gzip
from hashlib import sha256
from ipaddress import ip_address
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import antigravity_followups as antigravity_queue
import antigravity_hook_dispatch
import antigravity_launch
import antigravity_sessions
import antigravity_statusline
from app_native_bridge import relay_health
import claude_followups as claude_queue
import claude_launch
import claude_statusline
import cli_continuations
from confirmation_gate import pending_board_request, read_enabled
import folder_picker
import followup_outbox
import project_groups
from read_session import concise_messages, session_metadata
import session_hosts

from tatai import identity, paths, storage
from tatai.storage.wal_keeper import db_and_wal_signature
from tatai.core import archive_bridge, goal_ledger, hook_protocol, runtime_updater, schedule_store, worktree_integrator
from tatai.core.approvals.policy import HOST as TIER_HOST, TURBO as TIER_TURBO
from tatai.core.board import board_archived, CLIENT_DISCONNECT_ERRORS, remove_session_row
from tatai.core.dispatch import terminal_resume_command
from tatai.core.events import _worktree_snapshot, board_signature, cached_host_stamp_probe, content_stamp
from tatai.core.followup_state import _is_cli_runner, single_model_task_view
from tatai.core.dispatch_provenance import (
    enrich_dispatch_source, load_session_dispatch_sources, resolve_thread_dispatch, strip_internal_dispatch_fields,
)
from tatai.core.mid_turn import session_followup_wait_reason, session_supports_mid_turn_followup
from tatai.core.outbox import build_session_outbox, list_unlanded_by_session
from tatai.core.permissions import board_approvals, board_permissions
from tatai.core.prompts import editable_prompt, normalize_output_carrier
from tatai.core.quota_usage import HOSTS as QUOTA_HOSTS, WINDOWS as QUOTA_WINDOWS, valid_model_id
from tatai.core.session_search import is_visible_session
from tatai.core.transcripts import (
    cached_transcript_snapshot, persisted_tail_snapshot, read_transcript, read_transcript_image,
    transcript_since, transcript_tail_window, transcript_before_page, transcript_window_since,
)
from tatai.core.uploads import UPLOADED_SERVABLE_PATH_RE, uploaded_servable_path, is_video_id, media_content_type
from tatai.core.workspace import chat_folder
from tatai.hosts.antigravity.app import (
    antigravity_desktop_bridge_ready, antigravity_mid_turn_bridge_ready, schedule_unhide_background_conversation,
)
from tatai.hosts.antigravity.state import antigravity_is_headless, antigravity_launches, antigravity_prefs, antigravity_sidecar, antigravity_status, antigravity_stops, antigravity_waits, effective_antigravity_transport, get_antigravity_transport_mode, restore_antigravity_followup
from tatai.hosts.claude.state import backfill_claude_effort, claude_prefs, claude_status, claude_stops, claude_waits, restore_claude_followup
from tatai.hosts.codex.app import codex_project_roots, relay_connected
from tatai.hosts.origins import effective_session_transport, resolve_session_origin
from tatai.hosts import registry as host_registry
from tatai.remote.routes import UI_PREFERENCES_MAX_BODY
from tatai.web.auth import (
    DEFAULT_BOOTSTRAP_TTL, bootstrap_error_html, is_mermaid_frame_path, is_preview_frame_path,
    is_visual_sandbox_path, validate_next_path,
)
from tatai.web.handlers import goals, workflow, worktree
from tatai.web.handlers.codex import _is_app_bridge
from tatai.web.handlers.capability_sync import CAPABILITY_GET_ROUTES, CAPABILITY_POST_ROUTES, CAPABILITY_PUT_ROUTES
from tatai.web.handlers.extension_panels import EXTENSION_PANEL_GET_ROUTES, EXTENSION_PANEL_POST_ROUTES
from tatai.web.handlers.schedules import ScheduleHandlers
from tatai.web.handlers.sessions import (
    apply_topic_fields, build_recent_topics, load_custom_titles, load_session_topics,
    UI_PREFERENCES_FILENAME, _file_persist_lock, _peer_file_stamp, can_sync_private_ui_preferences,
    load_ui_preferences as _load_ui_preferences, normalize_topic_field, save_ui_preferences, set_custom_session_title,
)
from tatai.web.icons import HOST_ICON_APPS, host_app_icon
from tatai.web.limits import MAX_PROMPT_BODY
from tatai.web.static import (
    APPLE_TOUCH_ICON_PNG, FAVICON_ICO, LOCAL_PAGE_BYTES, MERMAID_FRAME_CSS, MERMAID_FRAME_HTML,
    MERMAID_FRAME_JS, VENDOR_SCRIPTS, VISUAL_SANDBOX_HASHED_NAME, VISUAL_SANDBOX_HTML,
)
from tatai.web.summary import get_service_activity, get_summary, post_internal_update_check

_LOG = logging.getLogger(__name__)

CLAUDE_LAUNCH_PATH_RE = re.compile('^/api/claude-launch/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$')
ANTIGRAVITY_LAUNCH_PATH_RE = re.compile('^/api/antigravity-launch/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$')
MESSAGE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/messages$')
NAMESPACED_MESSAGE_PATH_RE = re.compile('^/api/sessions/([a-z0-9][a-z0-9_-]{0,63}):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/messages$')
NODE_HEALTH_RE = re.compile('^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/health$')
NODE_MESSAGES_RE = re.compile('^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/messages$')
NODE_FOLLOWUP_RE = re.compile('^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/followup$')
HUMAN_INPUTS_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/human-inputs$')
NODE_APPROVAL_CREATE_RE = re.compile(r'^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/approvals$')
NODE_APPROVAL_DETAIL_RE = re.compile(r'^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/approvals/([A-Za-z0-9_-]{4,128})$')
NODE_APPROVAL_DECIDE_RE = re.compile(r'^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/approvals/([A-Za-z0-9_-]{4,128})/decide$')
NODE_APPROVAL_SYNC_RE = re.compile(r'^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/approvals/([A-Za-z0-9_-]{4,128})/sync$')
NODE_HUMAN_INPUTS_RE = re.compile('^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/human-inputs$')
ARCHIVE_BINDING_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/archive-binding$')
IMAGE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/images/(\\d+)/(\\d+)$')
UPLOAD_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/uploads$')
DRAFT_UPLOAD_PATH_RE = re.compile('^/api/drafts/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/uploads$')
FOLLOWUP_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/followup$')
APPROVAL_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/approval$')
WORKTREE_GET_PATH_RE = re.compile(r'^/api/sessions/([0-9a-f-]{36})/worktree/(status|diff)$')
SESSION_SETTLEMENT_PATH_RE = re.compile(r'^/api/sessions/([0-9a-f-]{36})/settlement$')
WORKTREE_POST_PATH_RE = re.compile(r'^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/worktree/(merge-preview|merge|resolve-conflict|skip-integration|integrator-deploy|integrator-troubleshoot|integrator-dismiss-blocker|integrator-cancel-queue|deploy-callback|remove|wait-promote|wait-cancel|settings)$')
SCHEDULE_PATH_RE = re.compile(r'/api/schedules/(sched_[0-9a-f]{12})')
SCHEDULE_RUNS_PATH_RE = re.compile(r'/api/schedules/(sched_[0-9a-f]{12})/runs')
SCHEDULE_ACTION_PATH_RE = re.compile(r'/api/schedules/(sched_[0-9a-f]{12})/(delete|pause|resume|extend|run-now|redeliver|transfer)')
SCHEDULE_CANCEL_PATH_RE = re.compile(r'/api/schedules/runs/(srun_[0-9a-f]{16})/cancel')
QUESTIONS_PATH_RE = re.compile('^/api/sessions/([0-9a-f-]{36})/questions$')
READ_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/read$')
VIEWED_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/viewed$')
ARCHIVE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/archive$')
PIN_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/pin$')
TITLE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/title$')
TOPIC_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/topic$')
TEAM_SESSION_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/team$')
TEAM_TRACE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/team/trace$')
GOALS_SESSION_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/goals$')
INTERRUPT_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/interrupt$')
CONFIRMATION_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/confirmation$')
CONFIRMATION_RESOLVE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/confirmation/resolve$')
SESSION_PERMISSION_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/permission$')
NODE_APPROVALS_RE = re.compile(r'^/api/nodes/([a-z0-9][a-z0-9_-]{0,63})/approvals$')
APPROVAL_TICKET_PATH_RE = re.compile('^/api/approvals/([A-Za-z0-9_-]{4,128})$')
APPROVAL_DECIDE_PATH_RE = re.compile('^/api/approvals/([A-Za-z0-9_-]{4,128})/decide$')
APPROVAL_SYNC_PATH_RE = re.compile('^/api/approvals/([A-Za-z0-9_-]{4,128})/sync$')
FILE_PREVIEW_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/file$')
FILE_RAW_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/file-raw$')
REMOTE_PAIRING_CONFIRM_RE = re.compile('^/api/remote/pairing/requests/([A-Za-z0-9_-]{1,64})/confirm$')
REMOTE_PAIRING_REJECT_RE = re.compile('^/api/remote/pairing/requests/([A-Za-z0-9_-]{1,64})/reject$')
REMOTE_DEVICE_RENAME_RE = re.compile('^/api/remote/devices/([A-Za-z0-9_-]{1,128})/rename$')
REMOTE_DEVICE_REVOKE_RE = re.compile('^/api/remote/devices/([A-Za-z0-9_-]{1,128})/revoke$')
PEER_RENAME_RE = re.compile('^/api/peers/([A-Za-z0-9_-]{43})/rename$')
PEER_REMOVE_RE = re.compile('^/api/peers/([A-Za-z0-9_-]{43})/remove$')
PEER_RECONNECT_RE = re.compile('^/api/peers/([A-Za-z0-9_-]{43})/reconnect$')
PEER_PROXY_RE = re.compile('^/api/peers/([A-Za-z0-9_-]{43})(/api/.*)$')
SESSION_SHARES_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/shares$')
SHARE_REVOKE_PATH_RE = re.compile('^/api/shares/([A-Za-z0-9_-]{22})/revoke$')
ADMIN_HOST_INSTALL_RE = re.compile('^/api/admin/hosts/([a-z0-9_-]{1,32})/install$')
ADMIN_HOST_UNINSTALL_RE = re.compile('^/api/admin/hosts/([a-z0-9_-]{1,32})/uninstall$')
ADMIN_HOST_REPAIR_RE = re.compile('^/api/admin/hosts/([a-z0-9_-]{1,32})/repair$')

# The code snapshot this process loaded (service_runtime.capture_runtime), reported by /health.
# scripts/server.py computes it before it imports tatai and sets it here.
RUNTIME = None


def get_page(self, path, match):
    extra_headers = {
        'X-Frame-Options': 'DENY',
        'Referrer-Policy': 'no-referrer',
    }
    if getattr(self, 'command', 'GET') == 'GET':
        principal = self.current_principal()
        auth = getattr(self.server, 'auth', None)
        if auth is not None and principal.authenticated and principal.kind == 'browser':
            cookie = auth.refresh_cookie_header_if_needed(getattr(self, 'headers', None))
            if cookie:
                extra_headers['Set-Cookie'] = cookie
    self.send_bytes(200, LOCAL_PAGE_BYTES, 'text/html; charset=utf-8', extra_headers=extra_headers)


MERMAID_ASSET_HEADERS = {
    'Cross-Origin-Resource-Policy': 'cross-origin',
    'Access-Control-Allow-Origin': '*',
}


def get_vendor_script(self, path, match):
    extra_headers = MERMAID_ASSET_HEADERS if path == '/assets/vendor/mermaid.min.js' else None
    self.send_bytes(200, VENDOR_SCRIPTS[path].read_bytes(), 'text/javascript; charset=utf-8',
                    extra_headers=extra_headers)


PREVIEW_FRAME_HTML = (
    b'<!doctype html>\n'
    b'<html lang="zh-CN">\n'
    b'<head>\n'
    b'<meta charset="utf-8">\n'
    b'<meta name="viewport" content="width=device-width,initial-scale=1">\n'
    b'<title>Tower Preview</title>\n'
    b'</head>\n'
    b'<body>\n'
    b'<script>\n'
    b'(function(){\n'
    b'  var rendered=false;\n'
    b"  var themeStyle='<style data-tower-theme-defaults>:root{--background:#f8fafc;--foreground:#0f172a;--card:#ffffff;--card-foreground:#0f172a;--card-border:#e2e8f0;--content:#f8fafc;--popover:#ffffff;--popover-foreground:#0f172a;--border:#e2e8f0;--input:#cbd5e1;--ring:#2563eb;--primary:#2563eb;--primary-foreground:#ffffff;--secondary:#f1f5f9;--secondary-foreground:#1e293b;--muted:#f1f5f9;--muted-foreground:#64748b;--accent:#eff6ff;--accent-foreground:#1d4ed8;--destructive:#dc2626;--destructive-foreground:#ffffff;--link:#2563eb;--success:#16a34a;--warning:#d97706;--error:#dc2626;--info:#0284c7;--chart-1:#2563eb;--chart-2:#0891b2;--chart-3:#7c3aed;--chart-4:#ea580c;--chart-5:#16a34a;--chart-6:#db2777;}</style>';\n"
    b'  function withThemeDefaults(html){\n'
    b'    var m=/<head(?:\\s[^>]*)?>/i.exec(html);\n'
    b'    if(m){var i=m.index+m[0].length;return html.slice(0,i)+themeStyle+html.slice(i);}\n'
    b'    return themeStyle+html;\n'
    b'  }\n'
    b"  window.addEventListener('message',function(ev){\n"
    b'    if(rendered)return;\n'
    b'    var d=ev&&ev.data;\n'
    b"    if(!d||d.type!=='tower-preview-render'||typeof d.html!=='string')return;\n"
    b'    rendered=true;\n'
    b'    document.open();\n'
    b'    document.write(withThemeDefaults(d.html));\n'
    b'    document.close();\n'
    b'  });\n'
    b"  try{window.parent.postMessage({type:'tower-preview-ready'},'*');}catch(e){}\n"
    b'})();\n'
    b'</script>\n'
    b'</body>\n'
    b'</html>\n'
)
PREVIEW_FRAME_CSP = (
    "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob: data: https:; "
    "style-src 'unsafe-inline' blob: data: https:; img-src data: blob: https: http:; "
    "font-src data: blob: https:; media-src data: blob: https:; "
    "frame-src blob: data:; child-src blob: data:; connect-src 'none'; "
    "frame-ancestors http://127.0.0.1:* http://localhost:*"
)


def get_preview_frame(self, path, match):
    self.send_bytes(
        200,
        PREVIEW_FRAME_HTML,
        'text/html; charset=utf-8',
        cache='no-cache',
        extra_headers={
            'Content-Security-Policy': PREVIEW_FRAME_CSP,
        },
    )


MERMAID_FRAME_CSP = (
    "default-src 'none'; script-src {origins}; style-src 'unsafe-inline' {origins}; img-src data: blob:; "
    "font-src data:; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors {origins}"
)
VISUAL_SANDBOX_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; child-src 'none'; "
    "object-src 'none'; media-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors {origins}"
)
MERMAID_HOST_RE = re.compile(r'(\[[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*\]|[A-Za-z0-9.-]+)(?::([0-9]{1,5}))?')


def _is_mermaid_local_host(host):
    match = MERMAID_HOST_RE.fullmatch(host)
    if not match:
        return False
    name, port = match.groups()
    if port is not None and not 1 <= int(port) <= 65535:
        return False
    try:
        address = ip_address(name.strip('[]'))
    except ValueError:
        name = name[:-1] if name.endswith('.') else name
        name = name.lower()
        if not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                   for label in name.split('.')):
            return False
        # Local DNS names are identified without resolving an untrusted Host header.
        return (bool(re.fullmatch(r'[a-z][a-z0-9-]*', name))
                or name.endswith(('.localhost', '.local', '.lan', '.home.arpa')))
    return address.is_loopback or address.is_link_local or address.is_private


def _frame_origins(port, host):
    origins = [f'http://127.0.0.1:{port}', f'http://localhost:{port}']
    if _is_mermaid_local_host(host) and f'http://{host}' not in origins:
        origins.append(f'http://{host}')
    return ' '.join(origins)


def get_mermaid_frame(self, path, match):
    origins = _frame_origins(self.server.server_port, self.headers.get('Host', ''))
    self.send_bytes(
        200,
        MERMAID_FRAME_HTML,
        'text/html; charset=utf-8',
        cache='no-cache',
        extra_headers={'Content-Security-Policy': MERMAID_FRAME_CSP.format(origins=origins)},
    )


def get_visual_sandbox(self, path, match):
    origins = _frame_origins(self.server.server_port, self.headers.get('Host', ''))
    versioned = path.rsplit('/', 1)[-1] == VISUAL_SANDBOX_HASHED_NAME
    self.send_bytes(
        200,
        VISUAL_SANDBOX_HTML,
        'text/html; charset=utf-8',
        cache='public, max-age=31536000, immutable' if versioned else 'no-cache',
        extra_headers={
            'Content-Security-Policy': VISUAL_SANDBOX_CSP.format(origins=origins),
            'X-Frame-Options': 'SAMEORIGIN',
            'Referrer-Policy': 'no-referrer',
        },
    )


def get_mermaid_frame_js(self, path, match):
    self.send_bytes(200, MERMAID_FRAME_JS, 'text/javascript; charset=utf-8', cache='public, max-age=86400',
                    extra_headers=MERMAID_ASSET_HEADERS)


def get_mermaid_frame_css(self, path, match):
    self.send_bytes(200, MERMAID_FRAME_CSS, 'text/css; charset=utf-8', cache='public, max-age=86400',
                    extra_headers=MERMAID_ASSET_HEADERS)


def get_favicon_ico(self, path, match):
    self.send_bytes(200, FAVICON_ICO, 'image/x-icon', cache='public, max-age=86400')


def get_apple_touch_icon(self, path, match):
    self.send_bytes(200, APPLE_TOUCH_ICON_PNG, 'image/png', cache='public, max-age=86400')


HEALTH_LOCK_TIMEOUT = 2.0
_HEALTH_DUMP_INTERVAL = 30.0
_health_dump_guard = threading.Lock()
_last_health_dump_at = 0.0


def _probe_board_lock(server, timeout=None):
    """Verify board.lock can be acquired promptly so deadlocks fail health probes."""
    global _last_health_dump_at
    lock = getattr(server, 'lock', None)
    acquire = getattr(lock, 'acquire', None)
    release = getattr(lock, 'release', None)
    if not callable(acquire) or not callable(release):
        return True
    wait = HEALTH_LOCK_TIMEOUT if timeout is None else float(timeout)
    try:
        acquired = acquire(timeout=wait)
    except TypeError:
        acquired = acquire()
    if acquired:
        release()
        return True
    now = time.monotonic()
    should_dump = False
    with _health_dump_guard:
        if now - _last_health_dump_at >= _HEALTH_DUMP_INTERVAL:
            _last_health_dump_at = now
            should_dump = True
    if should_dump:
        try:
            sys.stderr.write(f'\n[health] board.lock acquire timed out after {wait:.1f}s; dumping all threads:\n')
            sys.stderr.flush()
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        except Exception:
            pass
    return False


def get_health(self, path, match):
    if not _probe_board_lock(self.server):
        self.send_json(503, {
            'error': 'board_lock_timeout',
            'service': identity.SERVICE,
            'pid': RUNTIME['pid'],
            'runtime': dict(RUNTIME),
        })
        return
    status = {'service': identity.SERVICE, 'pid': RUNTIME['pid'],
        'runtime': dict(RUNTIME), 'booted_at': self.server.booted_at,
        'observed_since': self.server.observed_since}
    pending_switch = runtime_updater.read_pending_runtime_switch(
        paths.DATA_DIR,
        current_root=RUNTIME.get('root') if isinstance(RUNTIME, dict) else None,
    )
    if pending_switch:
        status['pending_runtime_switch'] = pending_switch
    if parse_qs(urlsplit(self.path).query).get('scope') != ['runtime']:
        status.update(native_relay=relay_health(),
            session_hosts={'codex': {'transport': 'native_relay'}, 'trae': session_hosts.status(),
                           'claude': claude_status(self.server),
                           'antigravity': antigravity_status(self.server)})
    self.send_json(200, status)


def _team_active_worker_pairs(tpub):
    """Return ordered unique `(role_id, worker_sid)` pairs across parallel slots plus head fallback."""
    pairs = []
    seen = set()
    fallback_role_id = tpub.get('active_role_id')
    for slot in (tpub.get('active_roles') or []):
        if not isinstance(slot, dict):
            continue
        slot_sid = slot.get('worker_sid')
        if not slot_sid or slot_sid in seen:
            continue
        seen.add(slot_sid)
        pairs.append((slot.get('role_id') or fallback_role_id, slot_sid))
    wsid = tpub.get('active_worker_sid')
    if wsid and wsid not in seen:
        seen.add(wsid)
        pairs.append((fallback_role_id, wsid))
    return pairs


def _board_state(server):
    return vars(server) if hasattr(server, '__dict__') else {}


def _board_dict(state, name):
    value = state.get(name)
    return value if isinstance(value, dict) else {}


def _pending_wait_questions(waits, session_id):
    pending = getattr(waits, 'pending', None) if waits is not None else None
    if not callable(pending):
        return []
    rows = pending(session_id, 'question')
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _pending_bridge_questions(bridge):
    if not _is_app_bridge(bridge):
        return []
    rows = bridge.pending_questions()
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _team_question_sids(root_sid, primary_sid, worker_pairs, worker_sids=()):
    # Match teams.question_session_id first, then look at the other active slots.
    sids = [primary_sid] + [sid for _, sid in worker_pairs if sid != root_sid]
    for sid in worker_sids:
        if sid and sid != root_sid:
            sids.append(sid)
    return list(dict.fromkeys(sids))


def _team_worker_sids(workers):
    return (worker.get('worker_session_id') for worker in (workers or {}).values() if isinstance(worker, dict))


def _sync_team_worker_activity(server, task, worker_sids):
    """Aggregate live timestamps and deduplicated subagents across all active team workers."""
    worker_timestamps = []
    raw_subagents = []
    max_subactivity = 0
    followups = _board_dict(_board_state(server), 'followups')
    for wsid in worker_sids:
        wtask_live = server.sessions.get(wsid) or {}
        wfollowup = followups.get(wsid)
        if not isinstance(wfollowup, dict):
            wfollowup = {}
        worker_subagents = wtask_live.get('active_subagents') or []
        for sub in worker_subagents:
            if not isinstance(sub, dict):
                continue
            raw_subagents.append(dict(sub))
            if type(sub.get('updated_at')) in (int, float):
                worker_timestamps.append(sub.get('updated_at'))
        worker_subactivity = wtask_live.get('subagent_activity_at')
        if type(worker_subactivity) in (int, float) and worker_subactivity > max_subactivity:
            max_subactivity = worker_subactivity
        worker_timestamps.extend((
            wtask_live.get('last_activity_at'),
            wtask_live.get('updated_at'),
            worker_subactivity,
        ))
        if wfollowup.get('status') in {'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'}:
            worker_timestamps.append(wfollowup.get('updated_at'))
    if raw_subagents:
        raw_subagents.sort(
            key=lambda sub: sub.get('updated_at') if type(sub.get('updated_at')) in (int, float) else 0.0,
            reverse=True,
        )
        deduped_subs = []
        seen_sub_ids = set()
        for sub in raw_subagents:
            sub_id = sub.get('id')
            if sub_id:
                if sub_id in seen_sub_ids:
                    continue
                seen_sub_ids.add(sub_id)
            deduped_subs.append(sub)
            if len(deduped_subs) >= 6:
                break
        if deduped_subs:
            task['active_subagents'] = deduped_subs
    worker_act = max((ts for ts in worker_timestamps if type(ts) in (int, float)), default=0)
    if worker_act > (task.get('last_activity_at') or 0):
        task['last_activity_at'] = worker_act
    if worker_act > (task.get('updated_at') or 0):
        task['updated_at'] = worker_act
    if max_subactivity > (task.get('subagent_activity_at') or 0):
        task['subagent_activity_at'] = max_subactivity


def _notify_board_changed(server):
    bump = getattr(server, 'bump_event_seq', None)
    if callable(bump):
        bump()


def _serialize_session_watch(job, *, task=None, followup=None, data_dir=None):
    """Small, stable public watch view; never expose scripts or continuation prompts."""
    meta = job.get('watch_meta') or {}
    view = {key: job.get(key) for key in (
        'job_id', 'name', 'status', 'root_run_id', 'interval_seconds', 'next_run_at', 'expires_at',
        'chain_expires_at',
    )}
    if job.get('pending_callback'):
        view['pending_callback'] = {key: job['pending_callback'].get(key) for key in (
            'event_id', 'status', 'trigger', 'wait_reason', 'last_error', 'excerpt',
            'attempt_count', 'max_attempts', 'next_attempt_at', 'needs_confirm_unarchive',
            'needs_confirm_restore_worktree', 'feishu_notify_status',
        )}
    target_kind = job.get('target_kind')
    target_cfg = job.get('target_config') or {}
    mode = job.get('mode') or (
        'session' if target_kind == 'session_watch'
        else 'observe' if target_kind == 'script_check' and target_cfg.get('condition') == 'observe'
        else 'predicate' if target_kind == 'script_check'
        else 'relay'
    )
    view.update(mode=mode,
                wakeup_count=job.get('wakeup_count', 0), chain_wakeups=job.get('chain_wakeups', 0),
                max_wakeups=job.get('max_wakeups', schedule_store.DEFAULT_WATCH_MAX_WAKEUPS),
                stalled_wakeups=job.get('stalled_wakeups', 0),
                can_extend=job.get('status') in ('active', 'paused', 'paused_error'),
                default_extend_seconds=schedule_store.DEFAULT_EXTEND_SECONDS,
                last_error=str(job.get('last_error') or '')[:240] or None,
                consecutive_failures=int(job.get('consecutive_failures') or 0))
    if target_kind == 'session_watch' and target_cfg.get('watch_session_id'):
        view['watch_session_id'] = target_cfg['watch_session_id']
    view.update({key: meta.get(key, '') for key in ('summary', 'stage')})
    view.update(external_ids=list(meta.get('external_ids') or []), check_count=meta.get('check_count', 0),
                last_check_at=meta.get('last_check_at'),
                last_check_excerpt=str(meta.get('last_check_excerpt') or '')[:240],
                paused_reason=meta.get('paused_reason'), paused_by=meta.get('paused_by'))
    if target_kind == 'script_check' and int(meta.get('unchanged_checks') or 0) >= 2:
        view['unchanged_checks'] = int(meta.get('unchanged_checks') or 0)
        if 'last_change_at' in meta:
            view['last_change_at'] = meta.get('last_change_at')
    for key in ('observe_last_state', 'observe_last_verdict', 'stagnant_last_verdict'):
        if key in meta:
            view[key] = str(meta[key] or '')[:120] if key == 'observe_last_state' else meta[key]
    from tatai.web.summary import periodic_watch_fields
    view.update(periodic_watch_fields(job, task=task, followup=followup,
                                     session_id=(task or {}).get('session_id'), data_dir=data_dir))
    return view


def _session_sort_key(task):
    return task.get('last_activity_at') or task.get('updated_at') or 0, task['session_id']


def _session_permission(snapshot, endpoint, sid):
    allowed, tiers, overrides = snapshot
    allowed_tiers = allowed.get(endpoint)
    if allowed_tiers == (TIER_HOST,):
        return TIER_HOST, None
    override = overrides.get(sid)
    if allowed_tiers is None:
        return TIER_HOST, override
    return (override if override in allowed_tiers else tiers.get(endpoint, TIER_TURBO)), override


def _session_has_live_state(task):
    return (task.get('is_repo_integrator')
            or task.get('status') in {'running', 'launching', 'starting'}
            or task.get('status_pending') or task.get('is_draft_creating')
            or task.get('needs_input') or task.get('awaiting_question') or task.get('desktop_awaiting_question')
            or task.get('awaiting') == 'question')


def _session_group_input(task):
    cwd = task['worktree']['repo_root'] if task['worktree'] else task.get('cwd')
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    name = task.get('project_name')
    return cwd, name if task.get('provider', 'codex') == 'codex' and isinstance(name, str) and name.strip() else None


@dataclass(frozen=True, slots=True)
class _EncodedSessionRow:
    source: dict
    key: tuple
    endpoint: str
    sort_key: tuple
    provider: str
    group_input: tuple | None
    encoded: bytes
    archived: bool = False
    integrator: bool = False
    digest: bytes = b''

    def __post_init__(self):
        if not self.digest:
            object.__setattr__(self, 'digest', sha256(self.encoded).digest()[:16])


@dataclass(frozen=True, slots=True)
class _SessionRowCache:
    context: tuple = ()
    rows: dict = field(default_factory=dict)
    groups: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _EncodedSessionRows:
    fragments: list
    providers: set
    cache: _SessionRowCache
    items: tuple = ()  # tuple of (sid, provider, archived, integrator, encoded, digest)


def _materialize_session_rows(projected, reused, cache_keys, previous, context, project_roots):
    """Apply the full list's grouping order to compact inputs from both kinds of rows."""
    ordered = [(_session_sort_key(task), _session_group_input(task), task, None) for task in projected]
    ordered.extend((row.sort_key, row.group_input, None, row) for row in reused)
    ordered.sort(key=lambda item: item[0], reverse=True)
    group_inputs = dict.fromkeys(group for _, group, _, _ in ordered if group is not None)
    context = (*context, tuple(group_inputs))
    if context == previous.context:
        groups = previous.groups
    else:
        # The first occurrence of a cwd/name pair determines naming and home aliases.
        # Later identical pairs cannot change either decision in project_groups.apply.
        inputs = [{'cwd': cwd, 'project_name': name} for cwd, name in group_inputs]
        project_groups.apply(inputs, project_roots)
        groups = {key: (row['project_root'], row['project_name']) for key, row in zip(group_inputs, inputs)}

    fragments, providers, cached, items = [], set(), {}, []
    for (_, sid), group, task, row in ordered:
        if row is not None:
            if group is not None and groups is not previous.groups and groups[group] != previous.groups[group]:
                task = json.loads(row.encoded)
                task['project_root'], task['project_name'] = groups[group]
                row = _EncodedSessionRow(row.source, row.key, row.endpoint, row.sort_key, row.provider, group,
                                         json.dumps(task, ensure_ascii=False).encode('utf-8'),
                                         archived=row.archived, integrator=row.integrator)
            cached[sid] = row
            provider, encoded, archived, integrator = row.provider, row.encoded, row.archived, row.integrator
            digest = row.digest
        else:
            root, name = groups[group] if group is not None else ('', task.get('project_name') or project_groups.FALLBACK_NAME)
            task.update(project_root=root, project_name=name)
            provider = task.get('provider') or 'codex'
            archived = bool(task.get('board_archived'))
            integrator = bool(task.get('is_repo_integrator'))
            encoded = json.dumps(task, ensure_ascii=False).encode('utf-8')
            digest = sha256(encoded).digest()[:16]
            if sid in cache_keys:
                source, key = cache_keys[sid]
                permissions = task['permission_tier'], task['permission_override']
                cached[sid] = _EncodedSessionRow(source, (*key, permissions), task['endpoint'],
                                                 _session_sort_key(task), provider, group, encoded,
                                                 archived=archived, integrator=integrator, digest=digest)
        fragments.append(encoded)
        providers.add(provider)
        items.append((sid, provider, archived, integrator, encoded, digest))
    return _EncodedSessionRows(fragments, providers, _SessionRowCache(context, cached, groups), tuple(items))


def _session_summary_rows(server, *, is_local, session_id=None, prune_children=False,
                          include_questions=False, slim=False, readonly=None, project_roots=None,
                          antigravity_bridge_ready=None, include_watches=False, row_cache=None,
                          include_unread_activity=False):
    from tatai.core import teams

    child_ids = cli_continuations.all_child_ids()
    hidden_team_workers = teams.all_hidden_worker_session_ids()
    perms = board_permissions(server)
    pending_counts = {}
    host_pending_counts = {}
    for ticket in board_approvals(server).pending():
        tsid = ticket.get('session_id')
        if tsid:
            pending_counts[tsid] = pending_counts.get(tsid, 0) + 1
            from tatai.core.approvals.model import is_business_ticket
            if not is_business_ticket(ticket):
                host_pending_counts[tsid] = host_pending_counts.get(tsid, 0) + 1
    team_flags = teams.runtime_flags()
    team_ids, history_ids, single_targets = team_flags
    continuations_map = cli_continuations.all_continuations()
    team_summaries = teams.all_team_summaries() if slim and session_id is None else None
    host_probe = cached_host_stamp_probe(server, continuations=continuations_map) if session_id is None else None
    team_stamp_meta = teams.all_session_stamp_meta() if session_id is None else None
    all_stamps = getattr(teams, 'all_ledger_stamps', None)
    team_ledger_stamps = all_stamps() if session_id is None and callable(all_stamps) else None
    outbox_stamps = followup_outbox.unlanded_stamps()
    pending_outbox_map = list_unlanded_by_session()
    agy_mode = get_antigravity_transport_mode()
    agy_bridge_ready = antigravity_bridge_ready
    if agy_bridge_ready is None:
        agy_bridge_ready = antigravity_mid_turn_bridge_ready(server, probe_direct=True)
    if readonly is None:
        readonly = storage.get_all_session_prefs(worktree.worktree_store(server).data_dir, 'worktree')
    wt_store = worktree.worktree_store(server)
    wt_snapshot = _worktree_snapshot(server, wt_store)
    records = wt_store.list_worktrees() if wt_snapshot is None else wt_snapshot['worktrees']
    deployments = worktree.deployment_records(server, records=records)
    conflicts = worktree.conflict_records(server, records=records)
    children = worktree_integrator.hidden_session_ids(
        server, rows=None if wt_snapshot is None else wt_snapshot['repo_integrators'],
    )
    slim_list = slim and session_id is None

    def integrator_stamp(task):
        return content_stamp(
            server, task, continuations=continuations_map, outbox_stamps=outbox_stamps,
            team_flags=team_flags, deploy_records=deployments, team_stamp_meta=team_stamp_meta,
            team_ledger_stamps=team_ledger_stamps, _probe=host_probe,
        )

    integrators = worktree_integrator.integrator_session_views(
        server, session_id=session_id, snapshot=wt_snapshot, slim=slim_list,
        content_stamp_for=integrator_stamp if slim_list else None,
    )
    list_snapshot = getattr(perms, 'list_snapshot', None)
    permission_snapshot = list_snapshot() if callable(list_snapshot) else None
    use_permission_snapshot = isinstance(permission_snapshot, tuple)
    row_revision_fn = getattr(server, 'session_row_revisions', None)
    with server.lock:
        launches = worktree._deployment_launches_locked(server)
        if prune_children:
            for cid in child_ids:
                remove_session_row(server.sessions, cid, reason='merged_cli_child', source='routes._session_summary_rows')
        board_state = _board_state(server)
        pinned_map = dict(_board_dict(board_state, 'pinned_sessions'))
        custom_titles = dict(_board_dict(board_state, 'custom_titles'))
        session_topics = dict(_board_dict(board_state, 'session_topics'))
        dispatch_sources = dict(_board_dict(board_state, 'session_dispatch_sources'))
        read_markers = dict(_board_dict(board_state, 'read_markers'))
        viewed_markers = dict(_board_dict(board_state, 'viewed_markers'))
        followups = {sid: dict(row) for sid, row in _board_dict(board_state, 'followups').items()
                     if isinstance(row, dict)}
        rollout_paths = dict(_board_dict(board_state, 'rollout_paths'))
        antigravity_transcripts = dict(_board_dict(board_state, 'antigravity_transcripts'))
        claude_transcripts = dict(_board_dict(board_state, 'claude_transcripts'))
        archived_sessions = dict(_board_dict(board_state, 'archived_sessions'))
        claude_stop_requests = dict(_board_dict(board_state, 'claude_stop_requests'))
        antigravity_stop_requests = dict(_board_dict(board_state, 'antigravity_stop_requests'))
        row_revs = (row_revision_fn() if row_cache is not None and slim and session_id is None
                    and host_probe is not None and use_permission_snapshot and callable(row_revision_fn) else None)
        if row_revs is None:
            row_cache = None
            source_rows = {sid: dict(task) for sid, task in server.sessions.items()}
        else:
            source_rows = dict(server.sessions.items())
            pending_cli = set(_board_dict(board_state, 'pending_cli_followups'))
            post_deploy = set(worktree._main_deploy_state(server)[1])
    summary_fn = getattr(goal_ledger, "list_public_ledger_summaries", None)
    goal_summaries = summary_fn(list(source_rows)) if callable(summary_fn) else {}
    session_view = SimpleNamespace(followups=followups, sessions=source_rows)
    hidden_deploys = worktree.hidden_deploy_session_ids(
        server, records=deployments, integrator_children=children, launches=launches,
    )
    visibility = SimpleNamespace(rollout_paths=rollout_paths)
    watches = None
    render_watches = include_questions or include_watches
    if render_watches or row_cache is not None:
        try:
            watches = schedule_store.list_watches_by_session(include_paused=True)
        except Exception as exc:
            _LOG.warning('Unable to load session watches (%s)', type(exc).__name__)
    if watches is None:
        active_watch_armed = schedule_store.active_watch_armed_times()
    else:
        active_watch_armed = {}
        for sid, jobs in watches.items():
            armed_at = max((schedule_store._watch_armed_at(job) for job in jobs if job['status'] == 'active'),
                           default=None)
            if armed_at is not None:
                active_watch_armed[sid] = armed_at
    callback_attention_sids = {sid for sid, jobs in (watches or {}).items()
                               if any(job.get('status') == 'callback_pending' for job in jobs)}
    for sid in callback_attention_sids:
        active_watch_armed.pop(sid, None)
    active_watch_sids = set(active_watch_armed)
    watches = watches or {}
    from tatai.core import team_orchestrator
    active_team_runs = team_orchestrator.active_team_run_ids()

    reused, cache_keys = [], {}
    project_roots = codex_project_roots() if project_roots is None else project_roots
    if row_cache is not None:
        store = worktree.worktree_store(server)
        settings = store.get_settings() if wt_snapshot is None else wt_snapshot['settings']
        context = (is_local, include_questions, agy_mode, agy_bridge_ready, settings['auto_merge_on_complete'],
                   settings['auto_deploy_after_merge'],
                   tuple((project_roots or {}).items()))
        eligible_rows = row_cache.rows if row_cache.context[:-1] == context else {}
        by_id, by_path = worktree._bound_records(store, records=records)
        waiter_rows = store.list_waiters() if wt_snapshot is None else wt_snapshot['waiters']
        waiters = {row['payload'].get('bound_session_id') or row['session_id'] for row in waiter_rows}
        question_cache = getattr(_board_state(server).get('questions'), 'cache', None)
        question_ids = set(question_cache) if isinstance(question_cache, dict) else set()
        question_ids.update(claude_waits(server).pending_session_ids())
        question_ids.update(antigravity_waits(server).pending_session_ids())
        question_ids.update(sid for sid, _ in hook_protocol.in_flight_question_registry(server).signature())
        active_team_ids, _, _ = teams.runtime_flags(active_only=True)
        # These sources also cover every candidate for a main-checkout concurrency warning.
        live_ids = question_ids.union(
            followups, pending_counts, pending_outbox_map, outbox_stamps, watches, claude_stop_requests,
            antigravity_stop_requests, by_id, waiters, deployments, conflicts, post_deploy, pending_cli,
            active_team_ids, active_team_runs, active_watch_sids,
        )
        external_checkouts, checked_folders = {}, {}
        data_dir = str(store.data_dir)

        def cold_row_key(task, sid):
            if sid in dispatch_sources:
                return None
            if sid in live_ids or single_targets.get(sid) or _session_has_live_state(task):
                return None
            revision = row_revs.get(sid)
            cwd = task.get('cwd')
            if revision is None or cwd in by_path:
                return None
            if cwd not in external_checkouts:
                external_checkouts[cwd] = worktree._external_checkout(cwd, data_dir, folder_cache=checked_folders)
            if external_checkouts[cwd] is not None:
                return None

            provider = task.get('provider', 'codex')
            entry = team_summaries.get(sid)
            meta = team_stamp_meta.get(sid)
            is_team, has_history = sid in team_ids, sid in history_ids
            if team_ledger_stamps is None and (is_team or has_history):
                return None
            # An idle team can derive the root's conversation stamp solely from its ledger.
            probes_root = not is_team or provider == 'antigravity' or (meta and meta[2] == sid)
            host_stamp = host_probe(task, cached_only=True) if probes_root else ''
            if host_stamp is None:
                return None

            public = (entry or {}).get('public')
            if not public and task.get('team'):
                return None
            worker_key = ()
            if meta or public:
                worker_sids = {meta[2]} if meta else set()
                if public:
                    worker_sids.update(entry['worker_sids'])
                    worker_sids.add(entry['coordinator_worker_sid'])
                    worker_sids.update(wsid for _, wsid in _team_active_worker_pairs(public))
                worker_sids.discard(None)
                worker_sids.discard(sid)
                workers = [(wsid, source_rows.get(wsid)) for wsid in sorted(worker_sids)]
                # Idle teams may still expose a Worker's questions, context or transcript stamp.
                if any(wsid in live_ids or (worker and _session_has_live_state(worker)) for wsid, worker in workers):
                    return None
                stamp_worker = source_rows.get(meta[2]) if meta and meta[2] in worker_sids else None
                worker_stamp = host_probe(stamp_worker, cached_only=True) if stamp_worker else ''
                if worker_stamp is None:
                    return None
                worker_key = (worker_stamp, tuple((row_revs.get(wsid), worker) for wsid, worker in workers))
            return (
                revision, custom_titles.get(sid), session_topics.get(sid), pinned_map.get(sid), read_markers.get(sid, 0),
                viewed_markers.get(sid, 0),
                archived_sessions.get(sid), (readonly.get(sid) or {}).get('main_readonly') is True,
                continuations_map.get(sid),
                (antigravity_transcripts.get(sid) if provider == 'antigravity' else
                 claude_transcripts.get(sid) if provider == 'claude' else None),
                rollout_paths.get(sid) if provider == 'codex' else None,
                host_stamp, entry, team_ledger_stamps.get(sid) if team_ledger_stamps is not None else None,
                meta, is_team, has_history, worker_key, goal_summaries.get(sid),
            )

    dirty = []
    for task in source_rows.values():
        if not is_visible_session(visibility, task, child_ids, hidden_team_workers, hidden_deploys):
            continue
        sid = task['session_id']
        if row_cache is not None and (key := cold_row_key(task, sid)) is not None:
            previous = eligible_rows.get(sid)
            # Source identity also protects against replacement of the tracked session map.
            if previous is not None and previous.source is task and previous.key == (
                *key, _session_permission(permission_snapshot, previous.endpoint, sid),
            ):
                reused.append(previous)
                continue
            cache_keys[sid] = task, key
        dirty.append(task)
    with server.lock:
        sessions = [single_model_task_view(session_view, task, single_targets=single_targets)[1] for task in dirty]
    sessions.sort(key=lambda task: (task.get('last_activity_at', task.get('updated_at', 0)), task['session_id']),
                  reverse=True)
    sessions.extend(integrators)
    summaries = sessions if session_id is None else [task for task in sessions if task['session_id'] == session_id]
    if row_cache is None and not summaries:
        return []
    question_views = []
    for task in summaries:
        # Rebuild from the authorized snapshot, including for share-guest views.
        task.pop('async_watches', None)
        if render_watches and watches.get(task['session_id']):
            task['async_watches'] = [_serialize_session_watch(job, task=task,
                followup=server.followups.get(task['session_id']), data_dir=getattr(server, 'data_dir', None))
                for job in watches[task['session_id']]]
        if task.get('is_repo_integrator'):
            task['supports_mid_turn_followup'] = False
            if not slim_list:
                task['content_stamp'] = integrator_stamp(task)
            active_run_sid = worktree_integrator.active_run_session_id(task.get('integrator'))
            task.update(pending_approvals=0, needs_approval=False)
            if active_run_sid:
                run_sids = _question_sids_for_session(
                    active_run_sid, team_ids=team_ids, single_targets=single_targets,
                    team_summaries=team_summaries,
                )
                lookup_sids = list(dict.fromkeys([active_run_sid, *run_sids]))
                task['pending_approvals'] = sum(pending_counts.get(sid, 0) for sid in lookup_sids)
                task['needs_approval'] = any(host_pending_counts.get(sid, 0) for sid in lookup_sids) or any(
                    followups.get(sid, {}).get('status') == 'needs_approval' for sid in lookup_sids
                )
                for sid in lookup_sids:
                    child = source_rows.get(sid) or {}
                    for key in ('desktop_awaiting_question', 'needs_input'):
                        if child.get(key):
                            task[key] = True
                    if child.get('awaiting_question'):
                        task['needs_input'] = True
                        task['awaiting'] = 'question'
                    elif child.get('awaiting') == 'question':
                        task['awaiting'] = 'question'
                question_views.append((task, lookup_sids))
            continue
        task.setdefault('provider', 'codex')
        task.setdefault('native_session_id', task['session_id'])
        sid = task['session_id']
        if (readonly.get(sid) or {}).get('main_readonly') is True:
            task['main_readonly'] = True
        native_sid = single_targets.get(sid) or sid
        question_sids = [native_sid]
        auto_title = task.get('title') or ''
        custom_title = custom_titles.get(sid) or None
        task['auto_title'] = auto_title
        task['custom_title'] = custom_title
        if custom_title:
            task['title'] = custom_title
        apply_topic_fields(task, session_topics.get(sid))
        tpath_hint = (
            antigravity_transcripts.get(native_sid) if task['provider'] == 'antigravity'
            else claude_transcripts.get(native_sid) if task['provider'] == 'claude'
            else None
        )
        rpath_hint = rollout_paths.get(native_sid) if task['provider'] == 'codex' else None
        origin_info = resolve_session_origin(task, transcript_path=tpath_hint, rollout_path=rpath_hint)
        task['origin'] = origin_info['origin']
        task['endpoint'] = origin_info['endpoint']
        if origin_info.get('sub_origin'):
            task['sub_origin'] = origin_info['sub_origin']
        ep = origin_info['endpoint']
        if use_permission_snapshot:
            task['permission_tier'], task['permission_override'] = _session_permission(permission_snapshot, ep, native_sid)
        else:
            task['permission_tier'] = perms.effective_tier_for(ep, native_sid)
            task['permission_override'] = None if perms.allowed_tiers(ep) == (TIER_HOST,) else perms.session_override(native_sid)
        pcount = pending_counts.get(sid, 0) + (pending_counts.get(native_sid, 0) if native_sid != sid else 0)
        task['pending_approvals'] = pcount
        if pcount > 0:
            task['needs_approval'] = True
        task['effective_transport'] = effective_session_transport(
            task, antigravity_mode=agy_mode, transcript_path=tpath_hint, rollout_path=rpath_hint, origin_info=origin_info,
        )
        pinned_at = pinned_map.get(sid)
        task['pinned'] = isinstance(pinned_at, (int, float))
        if task['pinned']:
            task['pinned_at'] = pinned_at
        task['content_stamp'] = content_stamp(
            server, task, continuations=continuations_map, outbox_stamps=outbox_stamps, team_flags=team_flags,
            deploy_records=deployments, conflict_records=conflicts, team_stamp_meta=team_stamp_meta,
            team_ledger_stamps=team_ledger_stamps, _probe=host_probe,
        )
        pending_outbox = pending_outbox_map.get(native_sid)
        if pending_outbox:
            task['pending_outbox'] = pending_outbox
        cont = continuations_map.get(native_sid)
        task['has_cli_continuation'] = bool(cont and cont.get('active_cli_id'))
        if is_local:
            cmd = terminal_resume_command(task, continuations=continuations_map)
            if cmd:
                task['resume_command'] = cmd
        if task['provider'] == 'claude':
            stop_ts = claude_stop_requests.get(native_sid)
            task['stop_requested'] = stop_ts is not None
            task['stop_stalled'] = _stop_is_stalled(stop_ts, time.time())
            task['needs_approval'] = False
        elif task['provider'] == 'antigravity':
            stop_ts = antigravity_stop_requests.get(native_sid)
            task['stop_requested'] = stop_ts is not None
            task['stop_stalled'] = _stop_is_stalled(stop_ts, time.time())
            task['needs_approval'] = False
        elif task['provider'] == 'codex':
            state = followups.get(native_sid)
            if not isinstance(state, dict):
                state = None
            task['needs_approval'] = bool(state and state.get('status') == 'needs_approval')
        if host_pending_counts.get(native_sid, 0) > 0:
            task['needs_approval'] = True
        team_info = tpub = None
        if sid in team_ids or sid in history_ids:
            if team_summaries is not None:
                entry = team_summaries.get(sid)
                if entry is not None:
                    tpub = entry['public']
                    if not entry['enabled']:
                        task['has_team_resume_config'] = True
                    worker_sids = entry['worker_sids']
                    coord_wsid = entry['coordinator_worker_sid']
                    coord_role = entry['coordinator_role_id']
            else:
                team_info = teams.get_team_session(sid, copy_result=False)
                tpub = teams.serialize_team_session(team_info, slim=slim)
                if team_info and tpub is None:
                    task['has_team_resume_config'] = True
                    if not slim:
                        task['team_resume_config'] = deepcopy(team_info['config'])
                if tpub:
                    worker_sids = _team_worker_sids(team_info.get('workers'))
                    coord_wsid = teams.coordinator_worker_sid(team_info)
                    coord_role = teams.coordinator_role_id(team_info['config'])
            if tpub:
                task['team'] = tpub
                if tpub.get('status') != 'running' and task.get('status') == 'running':
                    task['status'] = 'completed'
                    task.pop('turn_started_at', None)
                    task.pop('current_turn_tokens', None)
                    task.pop('current_turn_usage', None)
                    task.pop('active_subagents', None)
                if teams.checkpoint_requires_human(tpub.get('checkpoint')):
                    task['needs_input'] = True
                wsid = tpub.get('active_worker_sid')
                active_worker_pairs = _team_active_worker_pairs(tpub)
                question_sids = _team_question_sids(sid, wsid or sid, active_worker_pairs, worker_sids)
                external_worker_sids = [
                    worker_sid for _, worker_sid in active_worker_pairs if worker_sid != sid
                ]
                ctx_task = None
                ctx_role = None
                running_in_place = (tpub.get('status') == 'running' and wsid == sid)
                if tpub.get('status') == 'running':
                    for slot_role_id, slot_worker_sid in active_worker_pairs:
                        if slot_worker_sid == sid:
                            continue
                        wtask_ctx = session_view.sessions.get(slot_worker_sid)
                        if isinstance(wtask_ctx, dict) and (wtask_ctx.get('context_tokens') or 0) > 0:
                            ctx_task = wtask_ctx
                            ctx_role = slot_role_id
                            break
                if ctx_task is None and not running_in_place:
                    if coord_wsid and coord_wsid != sid:
                        ctask = session_view.sessions.get(coord_wsid)
                        if isinstance(ctask, dict) and (ctask.get('context_tokens') or 0) > 0:
                            ctx_task = ctask
                            ctx_role = coord_role
                if isinstance(ctx_task, dict):
                    for ck in ('context_tokens', 'context_limit', 'compaction_count', 'last_compaction_at'):
                        val = ctx_task.get(ck)
                        if val is not None:
                            task[ck] = val
                        else:
                            task.pop(ck, None)
                    if ctx_role:
                        task['context_source_role'] = ctx_role
                elif running_in_place and task.get('context_tokens') and tpub.get('active_role_id'):
                    task['context_source_role'] = tpub.get('active_role_id')
                if external_worker_sids:
                    if tpub.get('status') == 'running':
                        _sync_team_worker_activity(session_view, task, external_worker_sids)
                    total_wpcount = sum(pending_counts.get(worker_sid, 0) for worker_sid in external_worker_sids)
                    if total_wpcount > 0:
                        task['pending_approvals'] = pcount + total_wpcount
                    if any(host_pending_counts.get(worker_sid, 0) for worker_sid in external_worker_sids):
                        task['needs_approval'] = True
        idle_team_projection = team_summaries is not None and tpub and tpub.get('status') != 'running'
        task['supports_mid_turn_followup'] = not idle_team_projection and session_supports_mid_turn_followup(
            server, sid, task=task, team_info=team_info if tpub else None,
            single_targets=single_targets, active_team_runs=active_team_runs,
            antigravity_mode=agy_mode, transcript_path=tpath_hint, antigravity_bridge_ready=agy_bridge_ready,
        ) and not any(
            session_followup_wait_reason(
                server, question_sid, session_view.sessions.get(question_sid) or {}, followups.get(question_sid) or {},
            )
            for question_sid in question_sids if question_sid != sid
        )
        question_views.append((task, question_sids))
    with server.lock:
        question_sources = _snapshot_question_sources(
            server, {sid for _, sids in question_views for sid in sids}
        )
    for task, question_sids in question_views:
        _, data, deadline = _find_session_questions(
            server, question_sids, question_sources, routing_sid=task['session_id'],
        )
        _apply_session_questions(task, data, deadline, include_questions=include_questions)
        if (data or {}).get('pending') or task.get('needs_input') or task.get('needs_approval'):
            task['supports_mid_turn_followup'] = False
    if sessions:
        worktree.annotate_sessions(server, sessions, records=records, readonly=readonly, snapshot=wt_snapshot,
                                   slim=slim_list)
    for task in summaries:
        sid = task['session_id']
        task.pop('dispatch_source', None)
        if include_questions and dispatch_sources.get(sid):
            task['dispatch_source'] = enrich_dispatch_source(
                server, dispatch_sources[sid], custom_titles=custom_titles,
                sessions_map=source_rows, archived_map=archived_sessions)
        if sid in goal_summaries:
            task['goal_ledger'] = goal_summaries[sid] if slim else goal_ledger.serialize_public_ledger(sid)
        else:
            task.pop('goal_ledger', None)
        if task.get('worktree_conflict_running'):
            task['supports_mid_turn_followup'] = False
        task['unread'] = worktree.business_session_unread(
            task, read_markers.get(sid, 0), watch_armed_at=active_watch_armed.get(sid),
        )
        if sid in callback_attention_sids:
            task['unread'] = True
        task['unread_viewed'] = worktree.business_session_unread_viewed(
            task, viewed_markers.get(sid, 0), unread=task['unread'],
        )
        if include_unread_activity:
            task['_unread_activity_at'] = worktree.business_session_unread_activity_at(task)
        for key in ('app_unread', '_conflict_business_activity', '_conflict_alert_unread',
                    '_conflict_alert_at', '_deploy_terminal_notice_unread'):
            task.pop(key, None)
        task['board_archived'] = board_archived(task, archived_sessions.get(sid))
    if row_cache is not None:
        return _materialize_session_rows(summaries, reused, cache_keys, row_cache, context, project_roots)
    summaries.sort(key=_session_sort_key, reverse=True)
    # A Codex session can supply the project name for other sessions in its group.
    grouping = [
        dict(task, cwd=task['worktree']['repo_root']) if task['worktree'] else task
        for task in sessions
    ]
    project_groups.apply(grouping, project_roots)
    for task, grouped in zip(sessions, grouping):
        task.update(project_root=grouped['project_root'], project_name=grouped['project_name'])
    return summaries


def project_session_viewed_target(server, sid):
    """Use the session list's unread activity and content projection."""
    rows = _session_summary_rows(
        server, is_local=True, session_id=sid, include_questions=True, slim=True,
        antigravity_bridge_ready=False, include_unread_activity=True,
    )
    if rows:
        row = rows[0]
        return {'unread': bool(row['unread']),
                'activity_at': float(row.get('_unread_activity_at') or 0) if row.get('unread') else 0.0,
                'content_stamp': row.get('content_stamp')}
    with server.lock:
        if sid in server.sessions:
            return {'unread': False, 'activity_at': 0.0, 'content_stamp': None}
    return None


def serialize_session_by_id(server, session_id, *, is_local=True, include_questions=False):
    if not session_id:
        return None
    rows = _session_summary_rows(
        server, is_local=is_local, session_id=session_id, include_questions=include_questions,
    )
    return rows[0] if rows else None


def _with_session_summary(handler, body, *, server=None):
    sid = body.get('threadId')
    if sid:
        is_local = getattr(handler, 'from_local_browser', None)
        principal_fn = getattr(handler, 'current_principal', None)
        principal = principal_fn() if callable(principal_fn) else None
        include_questions = (
            getattr(principal, 'authenticated', None) is True
            and getattr(principal, 'kind', None) != 'share_guest'
        )
        try:
            summary = serialize_session_by_id(
                server if server is not None else handler.server, sid,
                is_local=is_local() is True if callable(is_local) else False,
                include_questions=include_questions,
            )
        except Exception:
            # A failed enrichment must not turn an already-launched session into a failed create.
            _LOG.exception('Unable to serialize new session %s', sid)
        else:
            if summary is not None:
                body['session'] = summary
        if getattr(principal, 'kind', None) != 'share_guest':
            board = server if server is not None else handler.server
            source = load_session_dispatch_sources(board).get(sid)
            if source:
                body['dispatch_source'] = enrich_dispatch_source(board, source)
                if isinstance(body.get('session'), dict):
                    body['session']['dispatch_source'] = body['dispatch_source']
    return body


_SESSIONS_CACHE_LIMIT = 8
_SESSION_ROW_CACHE_LIMIT = 4
_SESSIONS_DELTA_HISTORY_LIMIT = 64
_SINCE_REV_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


@dataclass(frozen=True, slots=True)
class _DeltaSnapshot:
    rev: str
    order: tuple
    hashes: dict


@dataclass
class _SessionsResponse:
    fingerprint: bytes
    encoded: bytes | None = None
    etag: str = ''
    compressed: bytes | None = None
    compression_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    rev: str = ''
    order: tuple = ()
    hashes: dict = field(default_factory=dict)
    fragments_by_id: dict = field(default_factory=dict)
    envelope_tail: bytes = b''
    booted_at: object = None
    include_archived: bool = True

    fragments: tuple = ()

    def ensure_full_encoded(self):
        with self.compression_lock:
            if self.encoded is None:
                boot = json.dumps(self.booted_at, ensure_ascii=False).encode('utf-8')
                prefix = b'{"booted_at": ' + boot + b', "sessions": ['
                suffix = b'], ' + self.envelope_tail[1:]
                fragments = self.fragments
                if len(fragments) < 2:
                    encoded = b''.join((prefix, *fragments, suffix))
                else:
                    encoded = b', '.join((prefix + fragments[0], *fragments[1:-1], fragments[-1] + suffix))
                self.etag = f'"{sha256(encoded).hexdigest()[:24]}"'
                self.encoded = encoded
                self.fragments = ()
            return self.encoded, self.etag


@dataclass
class _SessionsFlight:
    done: threading.Event = field(default_factory=threading.Event)
    response: _SessionsResponse | None = None


def _stop_is_stalled(timestamp, now):
    return type(timestamp) in (int, float) and now - timestamp >= 8.0


def _session_question_cache_state(server, followups, tasks, antigravity_transcripts, cached):
    bridges = []
    for sid, state in followups.items():
        bridge = state.get('bridge')
        if _is_app_bridge(bridge):
            bridges.append((sid, _pending_bridge_questions(bridge), bool(bridge.can_steer()),
                            bool(getattr(bridge, 'waiting_on_approval', False)),
                            bool(getattr(bridge, '_open_approvals', None))))
    deadline = time.monotonic() - 2
    expired = False
    results = {}
    for sid, (checked_at, result) in cached.items():
        task = tasks.get(sid, {})
        # A cache hit must never suppress QuestionService's next desktop IPC poll.
        if result.get('pending') or task.get('needs_input') or task.get('awaiting_question') or task.get('awaiting') == 'question':
            expired |= checked_at <= deadline
            results[sid] = result
    waits = []
    for queue in (claude_waits(server), antigravity_waits(server)):
        waits.append([
            (sid, [(t['id'], t['kind'], t['deadline'], t['detail']) for t in queue.pending(sid)])
            for sid in sorted(queue.pending_session_ids())
        ])
    desktop_tasks = (
        (sid, task) for sid, task in tasks.items()
        if task.get('provider') == 'antigravity'
        and (task.get('status') == 'running' or task.get('desktop_awaiting_question'))
    )
    desktop_questions = [
        (sid, _build_session_questions_for_sid(server, sid, task, None, antigravity_transcripts.get(sid)))
        for sid, task in sorted(desktop_tasks)
    ]
    in_flight = hook_protocol.in_flight_question_registry(server).signature()
    return (bridges, results, waits, desktop_questions, in_flight), expired


def _stalled_stop_requests(state):
    now = time.time()
    return tuple(
        sorted(sid for sid, ts in _board_dict(state, name).items() if _stop_is_stalled(ts, now))
        for name in ('claude_stop_requests', 'antigravity_stop_requests')
    )


def _session_list_memory(server, child_ids=()):
    with server.lock:
        for sid in child_ids:
            remove_session_row(server.sessions, sid, reason='merged_cli_child', source='routes._session_list_memory')
        state = _board_state(server)
        tasks = {sid: dict(task) for sid, task in server.sessions.items()}
        followups = {sid: dict(row) for sid, row in _board_dict(state, 'followups').items()
                     if isinstance(row, dict)}
        extra_state = {name: dict(_board_dict(state, name)) for name in (
            'pinned_sessions', 'claude_stop_requests', 'antigravity_stop_requests',
            'pending_cli_followups', 'rollout_paths', 'claude_transcripts', 'antigravity_transcripts',
            'custom_titles', 'session_topics', 'session_dispatch_sources', 'read_markers', 'viewed_markers', 'archived_sessions',
        )}
        _, deploy_results, _ = worktree._main_deploy_state(server)
        deploy_results = dict(deploy_results)
    return tasks, followups, extra_state, deploy_results, _stalled_stop_requests(extra_state)


def _session_list_memory_snapshot(server, child_ids=(), *, question_cache=None):
    revision_fn = getattr(server, 'memory_state_revision', None)
    if callable(revision_fn):
        with server.lock:
            for sid in child_ids:
                remove_session_row(server.sessions, sid, reason='merged_cli_child', source='routes._session_list_memory_snapshot')
            revision = revision_fn()
            if revision is not None:
                state = _board_state(server)
                followups = {sid: dict(row) for sid, row in _board_dict(state, 'followups').items()
                             if isinstance(row, dict)}
                _, deploy_results, _ = worktree._main_deploy_state(server)
                memory = (
                    revision, followups, dict(deploy_results), _stalled_stop_requests(state),
                    dict(_board_dict(state, 'pinned_sessions')), dict(_board_dict(state, 'pending_cli_followups')),
                )
                stamp = sha256(repr(memory).encode('utf-8', errors='backslashreplace')).digest()
                if question_cache is None:
                    return stamp, None, None, None
                desktop_ids = getattr(server, 'desktop_question_session_ids', None)
                desktop_ids = desktop_ids() if callable(desktop_ids) else None
                active_ids = getattr(server, 'active_session_ids', None)
                active_ids = active_ids(provider='antigravity') if callable(active_ids) else None
                if desktop_ids is None or active_ids is None:
                    agy_ids = {sid for sid, task in server.sessions.items()
                               if task.get('provider') == 'antigravity'
                               and (task.get('status') == 'running' or task.get('desktop_awaiting_question'))}
                else:
                    agy_ids = set(desktop_ids) | set(active_ids)
                tasks = {sid: dict(task) for sid in question_cache.keys() | agy_ids
                         if isinstance(task := server.sessions.get(sid), dict)}
                transcripts = _board_dict(state, 'antigravity_transcripts')
                hints = {sid: transcripts[sid] for sid in agy_ids if sid in transcripts}
                return stamp, tasks, followups, hints
    memory = _session_list_memory(server, child_ids)
    stamp = sha256(repr(memory).encode('utf-8', errors='backslashreplace')).digest()
    return stamp, memory[0], memory[1], memory[2]['antigravity_transcripts']


def _session_list_generation(server):
    from tatai.core import teams
    from tatai.storage.wal_keeper import db_and_wal_signature

    store = worktree.worktree_store(server)
    wt_cache = getattr(server, '_worktree_snapshot_cache', None)
    wt_generation = (wt_cache[0], wt_cache[2]) if wt_cache is not None else None
    from tatai.storage import db
    effective_signature = getattr(db, 'effective_worktree_db_signature', None)
    worktree_db = (effective_signature(store.data_dir) if effective_signature
                   else db_and_wal_signature(storage.db_path(store.data_dir)))
    return (wt_generation, store.write_revision(), worktree_db,
            teams._db_fingerprint(teams._db_file()), db_and_wal_signature(paths.DATA_DIR / 'schedules.sqlite3'))


def _session_list_inputs(server, include_known_computers):
    # Prune even on conditional requests. A continuation can reappear in a host scan.
    cache = getattr(getattr(server, 'questions', None), 'cache', None)
    cached_questions = cache.copy() if isinstance(cache, dict) else {}
    memory_stamp, tasks, followups, transcripts = _session_list_memory_snapshot(
        server, cli_continuations.all_child_ids(), question_cache=cached_questions,
    )
    questions, expired_questions = _session_question_cache_state(
        server, followups, tasks, transcripts, cached_questions,
    )
    signature = board_signature(server)
    generation = _session_list_generation(server)
    readonly = storage.get_all_session_prefs(worktree.worktree_store(server).data_dir, 'worktree')
    project_roots = codex_project_roots()
    agy_bridge_ready = antigravity_mid_turn_bridge_ready(server, probe_direct=True)
    payload = {
        'booted_at': server.booted_at, 'relay_connected': relay_connected(), 'trae': session_hosts.status(),
        'claude': claude_status(server), 'antigravity': antigravity_status(server),
        'installed_hosts': _installed_hosts_map(server, sessions=None),
        'ui_preferences': load_ui_preferences(server, include_known_computers=include_known_computers),
    }
    # The SSE signature covers transcript/ledger changes. The list also exposes
    # metadata and runtime controls that may change without changing a transcript.
    fingerprint = sha256(repr((
        signature, memory_stamp, cli_continuations.continuations_revision(), questions, readonly,
        generation[0], generation[-2:], db_and_wal_signature(paths.DATA_DIR / "goal-ledger.sqlite3"),
        project_roots, agy_bridge_ready, payload,
    )).encode('utf-8', errors='backslashreplace')).digest()
    return (fingerprint, readonly, project_roots, payload, not expired_questions, agy_bridge_ready,
            memory_stamp, generation, questions[-1])


def _encode_sessions(fingerprint, payload, *, fragments=None, rev='', order=(), hashes=None,
                     fragments_by_id=None, include_archived=True):
    booted_at = payload['booted_at']
    tail = json.dumps({key: value for key, value in payload.items() if key not in {'booted_at', 'sessions'}},
                      ensure_ascii=False).encode('utf-8')
    encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8') if fragments is None else None
    return _SessionsResponse(
        fingerprint, encoded, f'"{sha256(encoded).hexdigest()[:24]}"' if encoded is not None else '',
        rev=rev, order=order, hashes=hashes or {}, fragments_by_id=fragments_by_id or {},
        envelope_tail=tail, booted_at=booted_at, include_archived=include_archived,
        fragments=tuple(fragments) if fragments is not None else (),
    )


def _send_encoded_json_bytes(handler, encoded, etag):
    from tatai.web.handler import GZIP_MIN_BYTES, _accepts_gzip, _etag_matches

    headers = {'Vary': 'Accept-Encoding'}
    if _etag_matches(handler.headers.get('If-None-Match'), etag):
        handler._send_not_modified(etag, 'no-store', headers)
        return
    headers['ETag'] = etag
    if len(encoded) >= GZIP_MIN_BYTES and _accepts_gzip(handler.headers):
        encoded = gzip.compress(encoded, compresslevel=1 if len(encoded) >= 65536 else 5, mtime=0)
        headers['Content-Encoding'] = 'gzip'
    handler.send_bytes(200, encoded, 'application/json; charset=utf-8', extra_headers=headers)


def _send_sessions_response(handler, entry, *, base_snap=None):
    if base_snap is not None and entry.rev and entry.envelope_tail:
        upserted_fragments = [
            entry.fragments_by_id[sid]
            for sid in entry.order
            if base_snap.hashes.get(sid) != entry.hashes[sid]
        ]
        # Fall back to the cached full snapshot when more than half of rows changed.
        if len(upserted_fragments) <= max(4, len(entry.order) // 2):
            removed = [sid for sid in base_snap.order if sid not in entry.hashes]
            order_changed = entry.order != base_snap.order
            parts = [
                b'{"booted_at": ', json.dumps(entry.booted_at, ensure_ascii=False).encode('utf-8'),
                b', "delta": true, "base_rev": ', json.dumps(base_snap.rev, ensure_ascii=False).encode('utf-8'),
                b', "upserted": [', b', '.join(upserted_fragments),
                b'], "removed": ', json.dumps(removed, ensure_ascii=False).encode('utf-8'),
            ]
            if order_changed:
                parts.extend([b', "order": ', json.dumps(list(entry.order), ensure_ascii=False).encode('utf-8')])
            parts.extend([b', ', entry.envelope_tail[1:]])
            delta_encoded = b''.join(parts)
            delta_etag = f'"{sha256(delta_encoded).hexdigest()[:24]}"'
            _send_encoded_json_bytes(handler, delta_encoded, delta_etag)
            return
    # Import lazily because Handler imports the route table.
    from tatai.web.handler import GZIP_MIN_BYTES, _accepts_gzip, _etag_matches

    encoded, etag = entry.ensure_full_encoded()
    headers = {'Vary': 'Accept-Encoding'}
    if _etag_matches(handler.headers.get('If-None-Match'), etag):
        handler._send_not_modified(etag, 'no-store', headers)
        return
    headers['ETag'] = etag
    if len(encoded) >= GZIP_MIN_BYTES and _accepts_gzip(handler.headers):
        with entry.compression_lock:
            if entry.compressed is None:
                entry.compressed = gzip.compress(encoded, compresslevel=1, mtime=0)
            encoded = entry.compressed
        headers['Content-Encoding'] = 'gzip'
    handler.send_bytes(200, encoded, 'application/json; charset=utf-8', extra_headers=headers)


def _record_sessions_rev_locked(server, partition, order, hashes):
    """Derive a deterministic content revision token for this partition and record its hash snapshot."""
    histories = vars(server).setdefault('_sessions_delta_histories', OrderedDict())
    history = histories.get(partition)
    if history is None:
        history = histories[partition] = OrderedDict()
    histories.move_to_end(partition)
    if len(histories) > _SESSIONS_CACHE_LIMIT:
        histories.popitem(last=False)
    digest = sha256()
    for sid in order:
        digest.update(sid.encode('utf-8'))
        digest.update(b':')
        digest.update(hashes[sid])
    rev = 'r' + digest.hexdigest()[:20]
    if rev in history:
        history.move_to_end(rev)
    else:
        history[rev] = _DeltaSnapshot(rev, order, hashes)
        if len(history) > _SESSIONS_DELTA_HISTORY_LIMIT:
            history.popitem(last=False)
    return rev, history


def get_sessions(self, path, match):
    from tatai.web.handler import BaseHandler

    server = self.server
    use_fast_send = (getattr(self, 'headers', None) is not None and 'send_json' not in vars(self)
                     and getattr(type(self), 'send_json', None) is BaseHandler.send_json)
    principal = self.current_principal()
    is_local = self.from_local_browser()
    include_questions = principal.authenticated and principal.kind != 'share_guest'
    include_known_computers = can_sync_private_ui_preferences(self)
    query = parse_qs(urlsplit(getattr(self, 'path', path)).query)
    slim = 'full' not in query.get('detail', ())
    raw_group_id = (query.get('group_id') or [None])[0]
    raw_source_kind = (query.get('source_kind') or [None])[0]
    raw_topic_limit = (query.get('topic_limit') or [None])[0]
    raw_include_archived = (query.get('include_archived') or [None])[0]
    raw_since_rev = (query.get('since_rev') or [None])[0]
    since_rev = raw_since_rev if (isinstance(raw_since_rev, str) and _SINCE_REV_RE.fullmatch(raw_since_rev)) else None
    filter_active = raw_group_id is not None or raw_source_kind is not None
    if filter_active:
        try:
            group_id = normalize_topic_field('group_id', raw_group_id) if raw_group_id is not None else None
            source_kind = normalize_topic_field('source_kind', raw_source_kind) if raw_source_kind is not None else None
            topic_limit = int(raw_topic_limit) if raw_topic_limit not in (None, '') else 20
            if topic_limit < 1 or topic_limit > 100:
                raise ValueError('invalid topic_limit')
        except ValueError as exc:
            self.send_json(400, {'error': str(exc)})
            return
        include_archived = str(raw_include_archived or '').lower() in {'1', 'true', 'yes'}
        (_fp, readonly, roots, payload, _cacheable, bridge_ready, *_rest) = _session_list_inputs(
            server, include_known_computers,
        )
        all_sessions = _session_summary_rows(
            server, is_local=is_local, include_questions=include_questions, slim=slim,
            readonly=readonly, project_roots=roots, antigravity_bridge_ready=bridge_ready,
            row_cache=None,
        )
        filtered = [
            task for task in all_sessions
            if not task.get('is_repo_integrator')
            and (group_id is None or task.get('group_id') == group_id)
            and (source_kind is None or task.get('source_kind') == source_kind)
            and (include_archived or not task.get('board_archived'))
        ]
        recent_topics = build_recent_topics(
            filtered, group_id=group_id, source_kind=source_kind,
            limit=topic_limit, include_archived=include_archived,
        )
        observed_hosts = {task.get('provider') or 'codex' for task in filtered}
        installed_hosts = {host: available or host in observed_hosts for host, available in payload['installed_hosts'].items()}
        body = {
            'booted_at': payload.pop('booted_at'),
            'sessions': filtered,
            **payload,
            'installed_hosts': installed_hosts,
            'recent_topics': recent_topics,
        }
        if group_id is not None:
            body['group_id'] = group_id
            body['group_name'] = next((task.get('group_name') for task in filtered if task.get('group_name')), None)
        if source_kind is not None:
            body['source_kind'] = source_kind
        self.send_json(200, body)
        return
    include_archived_flag = True if raw_include_archived is None else (
        str(raw_include_archived).lower() not in {'0', 'false', 'no'}
    )
    row_partition = (is_local, include_questions, include_known_computers, slim, principal.kind, principal.authenticated)
    partition = (*row_partition, include_archived_flag)
    cache_lock = vars(server).setdefault('_sessions_cache_lock', threading.Lock())
    cache = vars(server).setdefault('_sessions_cache', OrderedDict())
    row_caches = vars(server).setdefault('_session_row_caches', OrderedDict())
    in_flight = vars(server).setdefault('_sessions_in_flight', {})
    (fingerprint, readonly, roots, payload, cacheable, bridge_ready,
     memory_stamp, generation, reservations) = _session_list_inputs(server, include_known_computers)
    flight_key = (partition, fingerprint)
    flight = None
    leader = False
    base_snap = None
    with cache_lock:
        previous = cache.get(partition)
        previous_rows = row_caches.get(row_partition) if use_fast_send and slim else None
        hit = cacheable and previous is not None and previous.fingerprint == fingerprint
        if hit:
            cache.move_to_end(partition)
            if since_rev:
                history = vars(server).get('_sessions_delta_histories', {}).get(row_partition)
                base_snap = history.get(since_rev) if history is not None else None
        elif use_fast_send:
            # Expired questions need a fresh poll. Concurrent callers can still share that poll.
            flight = in_flight.get(flight_key)
            if flight is None:
                flight = in_flight[flight_key] = _SessionsFlight()
                leader = True
    if hit:
        if use_fast_send:
            _send_sessions_response(self, previous, base_snap=base_snap)
        else:
            response = json.loads(previous.ensure_full_encoded()[0])
            response.pop('sessions_rev', None)
            self.send_json(200, response)
        return

    if flight is not None and not leader:
        if flight.done.wait(timeout=15.0) and flight.response is not None:
            with cache_lock:
                history = vars(server).get('_sessions_delta_histories', {}).get(row_partition)
                base_snap = history.get(since_rev) if (since_rev and history is not None) else None
            _send_sessions_response(self, flight.response, base_snap=base_snap)
            return

    try:
        sessions = _session_summary_rows(
            server, is_local=is_local, include_questions=include_questions, slim=slim,
            readonly=readonly, project_roots=roots, antigravity_bridge_ready=bridge_ready,
            row_cache=(previous_rows or _SessionRowCache()) if use_fast_send and slim else None,
        )
        encoded_rows = sessions if isinstance(sessions, _EncodedSessionRows) else None
        archived_count = 0
        archived_by_host = {}
        if encoded_rows is not None:
            observed_hosts = encoded_rows.providers
            visible_fragments = []
            order_list = []
            hashes = {}
            fragments_by_id = {}
            for sid, provider, archived, integrator, fragment, digest in encoded_rows.items:
                if archived and not integrator:
                    archived_count += 1
                    archived_by_host[provider] = archived_by_host.get(provider, 0) + 1
                if include_archived_flag or not archived or integrator:
                    visible_fragments.append(fragment)
                    order_list.append(sid)
                    fragments_by_id[sid] = fragment
                    hashes[sid] = digest
            order = tuple(order_list)
        else:
            observed_hosts = {task.get('provider') or 'codex' for task in sessions}
            visible_sessions = []
            for task in sessions:
                archived = bool(task.get('board_archived'))
                integrator = bool(task.get('is_repo_integrator'))
                provider = task.get('provider') or 'codex'
                if archived and not integrator:
                    archived_count += 1
                    archived_by_host[provider] = archived_by_host.get(provider, 0) + 1
                if include_archived_flag or not archived or integrator:
                    visible_sessions.append(task)
            visible_fragments = None
            order = tuple(task['session_id'] for task in visible_sessions)
            fragments_by_id = {}
            hashes = {}
            if use_fast_send:
                visible_fragments = []
                for task in visible_sessions:
                    sid = task['session_id']
                    fragment = json.dumps(task, ensure_ascii=False).encode('utf-8')
                    visible_fragments.append(fragment)
                    fragments_by_id[sid] = fragment
                    hashes[sid] = sha256(fragment).digest()[:16]
            sessions = visible_sessions
        installed_hosts = {host: available or host in observed_hosts for host, available in payload['installed_hosts'].items()}
        with cache_lock:
            if use_fast_send:
                rev, history = _record_sessions_rev_locked(server, row_partition, order, hashes)
                base_snap = history.get(since_rev) if since_rev else None
            else:
                rev, base_snap = '', None
        # Retain the send_json field order so existing ETags correspond to the same bytes.
        payload = {
            'booted_at': payload.pop('booted_at'),
            'sessions': None if visible_fragments is not None else sessions,
            **payload,
            'installed_hosts': installed_hosts,
            'include_archived': include_archived_flag,
            'archived_count': archived_count,
            'archived_by_host': archived_by_host,
        }
        if rev:
            payload['sessions_rev'] = rev
        if not use_fast_send:
            if slim:
                for task in sessions:
                    if 'team' in task:
                        task['team'] = deepcopy(task['team'])
            self.send_json(200, payload)
            return
        entry = _encode_sessions(
            fingerprint, payload, fragments=visible_fragments, rev=rev, order=order,
            hashes=hashes, fragments_by_id=fragments_by_id, include_archived=include_archived_flag,
        )
        if cacheable or encoded_rows is not None:
            latest_memory, *_ = _session_list_memory_snapshot(server)
            if (latest_memory == memory_stamp and _session_list_generation(server) == generation
                    and hook_protocol.in_flight_question_registry(server).signature() == reservations):
                with cache_lock:
                    publish_response = cacheable and cache.get(partition) is previous
                    if publish_response:
                        cache[partition] = entry
                        cache.move_to_end(partition)
                        if len(cache) > _SESSIONS_CACHE_LIMIT:
                            cache.popitem(last=False)
                    # Question-bearing rows never enter this cache, even when
                    # an expired question makes the full response uncacheable.
                    if (encoded_rows is not None and (publish_response or not cacheable)
                            and row_caches.get(row_partition) is previous_rows):
                        row_caches[row_partition] = encoded_rows.cache
                        row_caches.move_to_end(row_partition)
                        if len(row_caches) > _SESSION_ROW_CACHE_LIMIT:
                            row_caches.popitem(last=False)
                        current_rows = encoded_rows.cache.rows
                        for key, row_cache in row_caches.items():
                            if key != row_partition and row_cache.rows.keys() - current_rows.keys():
                                row_caches[key] = replace(row_cache, rows={
                                    sid: row for sid, row in row_cache.rows.items() if sid in current_rows
                                })
                    elif publish_response and encoded_rows is None and slim and use_fast_send:
                        row_caches.pop(row_partition, None)
        if leader:
            flight.response = entry
    finally:
        if leader:
            with cache_lock:
                in_flight.pop(flight_key)
                flight.done.set()
    _send_sessions_response(self, entry, base_snap=base_snap)


def get_session_search(self, path, match):
    self.handle_session_search()


def load_ui_preferences(board, *, include_known_computers=True):
    prefs_path = paths.DATA_DIR / UI_PREFERENCES_FILENAME
    with _file_persist_lock(board):
        try:
            signature = _peer_file_stamp(prefs_path)
        except OSError:
            signature = None
        with board.lock:
            previous = getattr(board, '_ui_preferences_file_signature', None)
            if previous != (prefs_path, signature) and getattr(board, '_ui_preferences_path', None) == prefs_path:
                board.ui_preferences = None
        result = _load_ui_preferences(board, include_known_computers=include_known_computers)
        with board.lock:
            board._ui_preferences_file_signature = (prefs_path, signature)
        return result


def get_ui_preferences(self, path, match):
    self.send_json(200, load_ui_preferences(self.server, include_known_computers=can_sync_private_ui_preferences(self)))


def post_ui_preferences(self, path, match):
    try:
        payload = self.read_browser_json(UI_PREFERENCES_MAX_BODY)
    except PermissionError:
        self.send_json(403, {'error': 'forbidden'})
        return
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        self.send_json(400, {'error': 'invalid json'})
        return
    if not isinstance(payload, dict) or not {'computer_order', 'known_computers', 'quick_links', 'last_team_preset_id'}.intersection(payload):
        self.send_json(400, {'error': 'computer_order, known_computers, quick_links or last_team_preset_id required'})
        return
    include_known = can_sync_private_ui_preferences(self)
    if {'known_computers', 'quick_links', 'last_team_preset_id'}.intersection(payload) and not include_known:
        self.send_json(403, {'error': 'forbidden'})
        return
    try:
        load_ui_preferences(self.server, include_known_computers=False)
        fields = ('computer_order', 'computer_order_updated_at', 'known_computers', 'quick_links', 'last_team_preset_id')
        updated = save_ui_preferences(self.server, **{key: payload[key] for key in fields if key in payload})
    except ValueError as exc:
        self.send_json(400, {'error': str(exc)})
        return
    except (OSError, PermissionError) as exc:
        self.send_json(500, {'error': str(exc)})
        return
    prefs = load_ui_preferences(self.server, include_known_computers=include_known)
    self.send_json(200, dict(prefs, ok=True, updated=updated))


def _host_installed(server, host_id, sessions=None):
    """Return True when `host_id` is installed and actively integrated (or has sessions) on this machine."""
    if sessions is not None:
        if any((item.get('provider') or 'codex') == host_id for item in sessions):
            return True
    else:
        try:
            with server.lock:
                if any((item.get('provider') or 'codex') == host_id for item in server.sessions.values()):
                    return True
        except Exception:
            pass
    try:
        registry = getattr(server, 'host_registry', None) or host_registry.get_registry()
        adapter = registry.get(host_id)
        if adapter is None:
            return False
        if callable(getattr(adapter, 'is_installed', None)) and not adapter.is_installed():
            return False
        hook_fn = getattr(adapter, 'hook_status', None)
        if callable(hook_fn):
            hstat = hook_fn(data_dir=paths.DATA_DIR, board=server)
            if isinstance(hstat, dict) and (hstat.get('configured') or hstat.get('connected')):
                return True
        return False
    except Exception:
        return True


def _installed_hosts_map(server, sessions=None):
    return {
        host_id: _host_installed(server, host_id, sessions=sessions)
        for host_id in ('codex', 'claude', 'antigravity')
    }


def get_hosts(self, path, match):
    query = parse_qs(urlsplit(self.path).query)
    refresh = query.get('refresh') == ['1']
    registry = getattr(self.server, 'host_registry', None) or host_registry.get_registry()
    probe_param = (query.get('probe') or [None])[0]
    probe = False if probe_param == '0' else True if probe_param == '1' else host_registry.default_probe_enabled(registry)
    self.send_json(200, registry.snapshot(board=self.server, data_dir=paths.DATA_DIR, refresh=refresh, detect=probe))


def get_events(self, path, match):
    self.stream_events()


def get_models(self, path, match):
    try:
        self.send_json(200, {
            'models': self.server.available_models(),
            'codex_channels': self.server.available_codex_channels(),
        })
    except Exception as exc:
        self.send_json(503, {'error': str(exc)[:400]})


def get_claude_launch(self, path, match):
    native = match.group(1)
    self.send_json(200, {'screen': claude_launch.screen_name(native),
                         'terminal': claude_launch.startup_screen(native, paths.DATA_DIR / 'claude-launch')})


def get_antigravity_launch(self, path, match):
    launch_id = match.group(1)
    with self.server.lock:
        info = dict(antigravity_launches(self.server).get(launch_id) or {})
    body = {
        'launchId': launch_id,
        'screen': antigravity_launch.screen_name(launch_id),
        'threadId': info.get('session_id'),
        'terminal': antigravity_launch.launch_terminal(launch_id, paths.DATA_DIR / 'antigravity-launch'),
    }
    self.send_json(200, _with_session_summary(self, body))


def get_folders(self, path, match):
    query = parse_qs(urlsplit(self.path).query)
    try:
        listing = folder_picker.list_folders((query.get('path') or [None])[0])
    except ValueError as exc:
        self.send_json(400, {'error': str(exc)})
    else:
        listing['claudeTrusted'] = claude_launch.is_trusted(listing['path'])
        listing['local'] = self.from_local_browser()
        self.send_json(200, listing)


def get_projects(self, path, match):
    host_param = parse_qs(urlsplit(self.path).query).get('host')
    if host_param == ['claude']:
        chat = chat_folder()  # offered separately as 不选择项目（纯聊天）
        self.send_json(200, {'projects': [p for p in claude_launch.trusted_projects() if p['rootPath'] != chat],
                             'needsTrust': claude_launch.needs_trust()})
    elif host_param == ['antigravity']:
        chat = chat_folder()
        projects = [p for p in antigravity_sessions.known_projects() if p['rootPath'] != chat]
        seen = {os.path.realpath(p['rootPath']) for p in projects}
        for root_path, name in sorted(codex_project_roots().items(), key=lambda pair: pair[1].lower()):
            if os.path.isdir(root_path):
                real = os.path.realpath(root_path)
                if real != chat and real not in seen:
                    seen.add(real)
                    projects.append({'projectId': real, 'name': name, 'rootPath': real,
                                     'isGitRepository': os.path.exists(os.path.join(real, '.git'))})
        for p in claude_launch.trusted_projects():
            real = os.path.realpath(p['rootPath'])
            if real != chat and real not in seen:
                seen.add(real)
                projects.append({'projectId': real, 'name': p['name'], 'rootPath': real,
                                 'isGitRepository': p['isGitRepository']})
        self.send_json(200, {'projects': projects})
    else:
        self.handle_projects()


def get_confirmation(self, path, match):
    from tatai.core import teams
    sid = teams.resolve_single_model_target(match.group(1)) or match.group(1)
    value = {'enabled': read_enabled(sid)}
    provider = session_hosts.owner(sid)['provider']
    if provider == 'claude':
        value.update(claude_prefs(self.server).get(sid), claude=True,
                     local=self.from_local_browser())
    elif provider == 'antigravity':
        with self.server.lock:
            launch_id = (self.server.sessions.get(sid) or {}).get('launch_id')
        headless = antigravity_launch.board_launched(launch_id, paths.DATA_DIR / 'antigravity-launch')
        value.update(antigravity_prefs(self.server).get(sid, headless=headless), antigravity=True,
                     headless=headless, local=self.from_local_browser())
    self.send_json(200, value)


def get_host_icon(self, path, match):
    icon = host_app_icon(*HOST_ICON_APPS[path])
    if icon is None:
        self.send_error(404)
    else:
        self.send_cached_bytes(icon, 'image/png', cache='private, max-age=86400')


_INITIAL_CLAUDE_USAGE_PATH = paths.CLAUDE_USAGE_PATH
_INITIAL_ANTIGRAVITY_USAGE_PATH = paths.ANTIGRAVITY_USAGE_PATH


def _merge_usage_snapshot(snapshot, db_snap):
    """Merge fresher SQLite usage snapshot into a probe_snapshot dict while keeping probe flags."""
    if not isinstance(db_snap, dict) or not db_snap.get('windows'):
        return snapshot
    cur_sampled = snapshot.get('sampledAt') if isinstance(snapshot, dict) else None
    cur_windows = snapshot.get('windows') if isinstance(snapshot, dict) else None
    db_sampled = db_snap.get('sampledAt')
    if (
        not cur_windows
        or not isinstance(cur_sampled, (int, float))
        or (isinstance(db_sampled, (int, float)) and db_sampled > cur_sampled)
    ):
        merged = dict(db_snap)
        if isinstance(snapshot, dict):
            if snapshot.get('sampling'):
                merged['sampling'] = True
        return merged
    return snapshot


def get_claude_usage_limits(self, path, match):
    force = parse_qs(urlsplit(self.path).query).get('refresh') == ['1']
    installed = _host_installed(self.server, 'claude')
    usage_dir = storage.resolve_patched_data_dir(paths.CLAUDE_USAGE_PATH, _INITIAL_CLAUDE_USAGE_PATH, paths.DATA_DIR)
    if force:
        snapshot = claude_statusline.sample_now(paths.DATA_DIR, force=True)
        try:
            storage.save_usage_snapshot(usage_dir, 'claude', snapshot)
        except Exception:
            pass
    else:
        snapshot = claude_statusline.probe_snapshot(paths.CLAUDE_USAGE_PATH)
        try:
            db_snap = storage.sync_usage_from_json(usage_dir, 'claude', paths.CLAUDE_USAGE_PATH)
            snapshot = _merge_usage_snapshot(snapshot, db_snap)
        except Exception:
            pass
        sampled_at = snapshot.get('sampledAt')
        windows = snapshot.get('windows') or []
        has_resets = any(isinstance(w, dict) and isinstance(w.get('resetsAt'), (int, float)) for w in windows)
        if installed and (not windows or not isinstance(sampled_at, (int, float))
                          or time.time() - sampled_at > claude_statusline.AUTO_PROBE_INTERVAL
                          or not has_resets):
            if claude_statusline.trigger_background_sample(paths.DATA_DIR):
                snapshot = dict(snapshot, sampling=True)
    snapshot = dict(snapshot)
    snapshot['installed'] = bool(installed or snapshot.get('windows'))
    if not snapshot['installed']:
        snapshot.setdefault('cliMissing', True)
    self.send_json(200, snapshot)


def get_antigravity_transport(self, path, match):
    self.send_json(200, {'mode': get_antigravity_transport_mode(),
                         'antigravity': antigravity_status(self.server)})


def get_antigravity_usage_limits(self, path, match):
    force = parse_qs(urlsplit(self.path).query).get('refresh') == ['1']
    installed = _host_installed(self.server, 'antigravity')
    usage_dir = storage.resolve_patched_data_dir(paths.ANTIGRAVITY_USAGE_PATH, _INITIAL_ANTIGRAVITY_USAGE_PATH, paths.DATA_DIR)
    if force:
        snapshot = antigravity_statusline.sample_now(paths.DATA_DIR, force=True)
        try:
            storage.save_usage_snapshot(usage_dir, 'antigravity', snapshot)
        except Exception:
            pass
    else:
        snapshot = antigravity_statusline.probe_Snapshot(paths.ANTIGRAVITY_USAGE_PATH)
        try:
            db_snap = storage.sync_usage_from_json(usage_dir, 'antigravity', paths.ANTIGRAVITY_USAGE_PATH)
            snapshot = _merge_usage_snapshot(snapshot, db_snap)
        except Exception:
            pass
        sampled_at = snapshot.get('sampledAt')
        if installed and (not snapshot.get('windows') or not isinstance(sampled_at, (int, float)) or time.time() - sampled_at > 600):
            if antigravity_statusline.trigger_background_sample(paths.DATA_DIR):
                snapshot = dict(snapshot, sampling=True)
    snapshot = dict(snapshot)
    snapshot['installed'] = bool(installed or snapshot.get('windows'))
    if not snapshot['installed']:
        snapshot.setdefault('cliMissing', True)
    self.send_json(200, snapshot)


def get_usage_limits(self, path, match):
    installed = _host_installed(self.server, 'codex')
    try:
        data = dict(self.server.available_usage_limits())
        data['installed'] = bool(installed or data.get('windows'))
        self.send_json(200, data)
    except Exception as exc:
        if not installed:
            self.send_json(200, {'windows': [], 'installed': False})
            return
        self.send_json(503, {'error': str(exc)[:400], 'installed': True})


def get_aiden_usage_limits(self, path, match):
    force = parse_qs(urlsplit(self.path).query).get('refresh') == ['1']
    try:
        data = dict(self.server.available_aiden_usage_limits(force=force))
        data['installed'] = bool(data.get('installed') or data.get('windows'))
        self.send_json(200, data)
    except Exception as exc:
        self.send_json(503, {'error': str(exc)[:400], 'installed': False, 'windows': []})


def get_quota_usage(self, path, match):
    defaults = {'host': 'codex', 'window': '7d', 'model': 'all', 'refresh': '0'}
    try:
        raw = urlsplit(self.path).query
        if re.search(r'%(?![0-9A-Fa-f]{2})', raw):
            raise ValueError('invalid query encoding')
        query = parse_qs(raw, keep_blank_values=True, strict_parsing=True, errors='strict', max_num_fields=4) if raw else {}
        if any(key not in defaults or len(values) != 1 for key, values in query.items()):
            raise ValueError('invalid query')
        params = {**defaults, **{key: values[0] for key, values in query.items()}}
        if (params['host'] not in QUOTA_HOSTS or params['window'] not in QUOTA_WINDOWS
                or params['refresh'] not in ('0', '1') or not valid_model_id(params['model'])):
            raise ValueError('invalid value')
    except ValueError:
        self.send_json(400, {'ok': False, 'error': '额度消耗筛选参数无效'})
        return

    with self.server.lock:
        custom_titles = _board_dict(_board_state(self.server), 'custom_titles')
        session_info = {
            sid: {
                'title': custom_titles.get(sid) or task.get('title'),
                'provider': task.get('provider') or 'codex',
                'model': task.get('model'),
                'cwd': task.get('cwd'),
                'project_root': task.get('project_root'),
                'project_name': task.get('project_name'),
                'last_activity_at': task.get('last_activity_at') or task.get('updated_at'),
                'navigable': not task.get('is_team_worker') and bool(
                    task.get('observed_by_board') or task.get('created_by_board')
                    or task.get('provider') == 'trae' or sid in self.server.rollout_paths
                ),
            }
            for sid, task in self.server.sessions.items()
        }
    report = self.server.quota_usage.report(params['host'], params['window'], params['model'],
                                           refresh=params['refresh'] == '1', session_info=session_info,
                                           codex_roots=codex_project_roots())
    self.send_json(200, report)


def get_archive_binding(self, path, match):
    from tatai.core import teams

    if self.current_principal().kind == 'share_guest':
        self.send_json(403, {'error': 'forbidden'})
        return

    session_id = match.group(1)
    with self.server.lock:
        task = self.server.sessions.get(session_id)
        if task is not None:
            task = dict(task)
    if (task and task.get('is_repo_integrator')) or worktree_integrator.integrator_row(self.server, session_id):
        self.send_json(200, {'ok': True, 'bound': False, 'binding': None})
        return
    if task is None and not teams.has_team_history(session_id):
        self.send_json(404, {'error': 'task not observed'})
        return

    aliases = (teams.resolve_single_model_target(session_id), (task or {}).get('native_session_id'))
    candidates = tuple(dict.fromkeys(sid for sid in aliases if sid and sid != session_id))
    binding = archive_bridge.fetch_session_binding(session_id, candidate_ids=candidates)
    self.send_json(200, {'ok': True, 'bound': binding is not None, 'binding': binding})


def get_messages(self, path, match):
    from tatai.core import teams

    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
    is_guest = self.current_principal().kind == 'share_guest'
    final_only = query.get('final_only') == ['1']
    include_meta = not is_guest and query.get('include_meta') == ['1']
    tail_param = query.get('tail', [])
    tail = None
    if tail_param:
        try:
            if len(tail_param) != 1 or not re.fullmatch(r'[0-9]+', tail_param[0]) or int(tail_param[0]) < 1:
                raise ValueError
            tail = int(tail_param[0])
        except ValueError:
            self.send_json(400, {'error': 'tail must be a positive integer'})
            return

    window_params = {}
    for key, minimum in (('ws', 0), ('max_delta', 1), ('tail_fallback', 1), ('before', 0), ('limit', 1)):
        values = query.get(key)
        if values is None:
            continue
        try:
            if len(values) != 1 or not re.fullmatch(r'[0-9]+', values[0]) or int(values[0]) < minimum:
                raise ValueError
            window_params[key] = int(values[0])
        except ValueError:
            self.send_json(400, {'error': key + ' must be a ' + ('nonnegative' if minimum == 0 else 'positive') + ' integer'})
            return
    window_start = window_params.get('ws', 0)
    before = window_params.get('before')

    session_id = match.group(1)
    resolved_from = None
    with self.server.lock:
        task = self.server.sessions.get(session_id)
        if task is not None:
            task = dict(task)
    if task is None:
        resolver = getattr(self.server, 'resolve_or_restore_session', None)
        if callable(resolver):
            try:
                task = resolver(session_id)
            except (storage.StorageError, sqlite3.Error, OSError):
                self.send_json(503, {'error': 'session storage temporarily unavailable'})
                return
    if task is None:
        snapshot = _worktree_snapshot(self.server, worktree.worktree_store(self.server))
        task = next(iter(worktree_integrator.integrator_session_views(
            self.server, session_id=session_id, snapshot=snapshot,
        )), None)
    has_history = teams.has_team_history(session_id)
    # The authorization check is scoped to the requested path for share guests.
    if task is None and not has_history and not is_guest and query.get('resolve_alias') == ['1']:
        hidden = teams.all_hidden_worker_session_ids()
        with self.server.lock:
            matches = [
                (sid, item) for sid, item in self.server.sessions.items()
                if sid not in hidden and not item.get('is_team_worker') and item.get('native_session_id') == session_id
            ]
            if len(matches) == 1:
                resolved_from = session_id
                session_id, task = matches[0]
                task = dict(task)
        if resolved_from:
            has_history = teams.has_team_history(session_id)
    if task is None and (is_guest or not has_history):
        self.send_json(404, {'error': 'task not observed'})
        return

    # Taken before reading: if the transcript grows meanwhile, the list's newer stamp asks again.
    stamp = teams.ledger_stamp(session_id) if task is None else content_stamp(self.server, task)
    include_question_cards = not is_guest
    include_pending_questions = not is_guest and (final_only or include_meta)
    since_param = query.get('since', [''])[0]
    rev_param = query.get('rev', [''])[0]
    stamp_param = query.get('stamp', [''])[0]
    pv_param = query.get('pv', ['1'])
    try:
        protocol_version = int(pv_param[0]) if len(pv_param) == 1 else 1
    except ValueError:
        protocol_version = 1
    try:
        since_int = int(since_param)
    except ValueError:
        since_int = -1
    raw = None
    tail_snapshot = False
    if not (final_only or include_meta) and (tail is not None or before is not None or (stamp_param == str(stamp) and since_param and rev_param)):
        cached = cached_transcript_snapshot(
            self.server, session_id, has_history=has_history,
            ledger_only=task is None, include_question_cards=include_question_cards,
        )
        if (cached is not None and (tail is not None or before is not None or (
                since_int == cached['message_count'] and 0 <= window_start <= cached['message_count']
                and rev_param == str(cached['revision'])))):
            if task and task.get('is_repo_integrator'):
                # This snapshot validates each child version, source title and pending outbox entry.
                raw = cached['result']
            else:
                target = teams.resolve_single_model_target(session_id)
                if not (followup_outbox.has_unlanded(session_id) or (target and followup_outbox.has_unlanded(target))):
                    # Outbox state is reconciled separately from the stored transcript.
                    snapshot_stamp = stamp if task is None else content_stamp(self.server, task, include_outbox=False)
                    if snapshot_stamp == cached['content_stamp']:
                        raw = cached['result']
    if raw is None and not (final_only or include_meta) and tail is not None and before is None:
        snapshot_stamp = stamp if task is None else content_stamp(self.server, task, include_outbox=False)
        raw = persisted_tail_snapshot(self.server, session_id, content_stamp=snapshot_stamp, tail=tail,
                                      ledger_only=task is None, include_question_cards=include_question_cards)
        tail_snapshot = raw is not None
    if raw is None:
        raw = read_transcript(
            self.server, session_id, ledger_only=task is None, include_question_cards=include_question_cards,
            copy_result=False,
        )
    raw_messages = raw.get('messages') or []
    if raw.get('source') == 'trae_hooks':
        from tatai.core.session_refs import present_trae_reference_message

        # TRAE persists the prompt it received, including Tower's delivery wrappers.
        raw_messages = [present_trae_reference_message(msg) for msg in raw_messages]
        raw = dict(raw, messages=raw_messages)
    followup, outbox, queued = None, [], []
    if task is not None and not task.get('is_repo_integrator'):
        landed = [m for m in raw_messages if not (m.get('worktree_deploy_child') or m.get('worktree_conflict_child'))]
        if include_question_cards:
            landed = [m for m in landed if (m.get('team_meta') or {}).get('kind') != 'user_confirmation']
        followup, outbox, _ = self._session_followup_payload(session_id, messages=landed)
        queued = self._public_queued_messages(session_id)
    elif task is not None and not is_guest:
        followup, outbox, _ = self._session_followup_payload(session_id)

    info = teams.get_team_session(session_id, allow_migration=False) if has_history and (final_only or include_meta) else None
    state = dict((info or {}).get('state') or {})
    if info:
        state.setdefault('enabled', True)
    if final_only:
        running = task is not None and (
            state.get('status') == 'running' if state.get('enabled') is True else
            task.get('status') == 'running' or (followup or {}).get('status') in {'starting', 'running'}
        )
        raw = dict(raw, messages=concise_messages(raw_messages, running=running))

    messages = raw.get('messages') or []
    unchanged = (tail is None and before is None and 0 <= window_start <= len(messages) and since_int == len(messages) and rev_param == str(raw.get('revision', ''))
                 and bool(rev_param) and stamp_param == str(stamp))
    if tail_snapshot:
        data = dict(raw, window_reset=True)
    elif before is not None:
        data = transcript_before_page(raw, before, window_params.get('limit', 40))
    elif tail is not None and protocol_version >= 3:
        data = transcript_tail_window(raw, tail)
    elif tail is not None:
        start = max(0, len(messages) - tail)
        data = dict(raw, messages=messages[start:], start=start, total=len(messages))
    elif unchanged:
        data = dict(raw, messages=[], start=len(messages), total=len(messages), unchanged=True,
                    window_start=window_start, has_more=window_start > 0)
    elif since_param and (protocol_version >= 3 or any(key in window_params for key in ('ws', 'max_delta', 'tail_fallback'))):
        data = transcript_window_since(raw, since_int, window_start=window_start,
                                       max_delta=window_params.get('max_delta'),
                                       tail_fallback=window_params.get('tail_fallback'),
                                       protocol_version=protocol_version)
    else:
        data = transcript_since(raw, since_param, protocol_version=protocol_version)
        if final_only:
            data = dict(data, start=data.get('start', 0), total=len(messages))
    if is_guest:
        if any('referenced_sessions' in msg for msg in data['messages']):
            data = dict(data, messages=[
                {key: value for key, value in msg.items() if key != 'referenced_sessions'}
                for msg in data['messages']
            ])
    elif has_history:
        # Queued and steered team turns already have a durable receipt keyed by the ledger request ID.
        pending_refs = [
            msg['request_id'] for msg in data['messages']
            if msg.get('role') == 'user' and msg.get('request_id') and not msg.get('referenced_sessions')
        ]
        refs_by_request = followup_outbox.references_for_team_messages(session_id, pending_refs)
        if refs_by_request:
            data = dict(data, messages=[
                dict(msg, referenced_sessions=refs_by_request[msg['request_id']])
                if msg.get('role') == 'user' and msg.get('request_id') in refs_by_request
                and not msg.get('referenced_sessions') else msg
                for msg in data['messages']
            ])
    if include_meta:
        meta_task = dict(task or {})
        if task is not None and not task.get('is_team_root'):
            meta_task['native_session_id'] = task.get('native_session_id') or session_id
            meta_task['provider'] = task.get('provider') or 'codex'
        if info and task is None:
            original = next((worker for worker in info['workers'].values()
                             if worker['worker_session_id'] == session_id), {})
            meta_task = dict(original)
        meta_task['title'] = load_custom_titles(self.server).get(session_id) or meta_task.get('title')
        apply_topic_fields(meta_task, load_session_topics(self.server).get(session_id))
        converted = bool(info and not (state.get('virtual_root') or meta_task.get('is_team_root'))) or any(
            (m.get('team_meta') or {}).get('imported_baseline') is True for m in raw_messages
        )
        meta = session_metadata(
            session_id, meta_task, state, has_history=has_history, converted=converted,
            updated_at=(info or {}).get('updated_at'), resolved_from=resolved_from,
        )
        if not is_guest:
            source = load_session_dispatch_sources(self.server).get(session_id)
            if source:
                meta['dispatch_source'] = enrich_dispatch_source(self.server, source,
                    custom_titles=load_custom_titles(self.server))
        data = dict(data, session_meta=meta)
    if include_pending_questions and task is not None:
        questions = _session_questions(self, session_id) or {}
        if questions.get('pending'):
            data = dict(data, pending_questions=questions['pending'])
    self.send_json(200, dict(data, stamp=stamp, followup=followup, queued_messages=queued, outbox=outbox,
                                  goal_ledger=goal_ledger.serialize_public_ledger(session_id)))


def get_transcript_image(self, path, match):
    (session_id, message_index, image_index) = match.groups()
    principal = self.current_principal()
    is_guest = principal.kind == 'share_guest'
    with self.server.lock:
        known = session_id in self.server.sessions
    if not known:
        self.send_error(404)
        return
    image = read_transcript_image(
        self.server, session_id, int(message_index), int(image_index), include_question_cards=not is_guest,
    )
    if image is None:
        self.send_error(404)
        return
    from tatai.core.image_preview import maybe_optimize_remote_image
    out_data, out_type = maybe_optimize_remote_image(
        image[1], image[0], remote=principal.kind in {'remote_device', 'share_guest'},
    )
    self.send_cached_bytes(out_data, out_type, cache='private, max-age=604800')


def get_uploaded_image(self, path, match):
    (session_id, image_id) = match.groups()
    with self.server.lock:
        known = (
            session_id in self.server.sessions
            or session_id in antigravity_launches(self.server)
            or any(t.get('launch_id') == session_id for t in self.server.sessions.values())
        )
    if not known:
        self.send_error(404)
        return
    try:
        image_path = uploaded_servable_path(session_id, image_id)
        if is_video_id(image_id):
            video_file = image_path.open('rb')
        else:
            image = image_path.read_bytes()
    except (OSError, ValueError):
        self.send_error(404)
        return
    content_type = media_content_type(image_id)
    if is_video_id(image_id):
        with video_file:
            total = os.fstat(video_file.fileno()).st_size
            start, end, status = 0, total - 1, 200
            raw_range = self.headers.get('Range')
            if raw_range is not None:
                try:
                    range_match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', raw_range.strip())
                    if range_match is None or not any(range_match.groups()) or total == 0:
                        raise ValueError('range')
                    first, last = range_match.groups()
                    if first:
                        start = int(first)
                        end = min(int(last), total - 1) if last else total - 1
                        if start >= total or end < start:
                            raise ValueError('range')
                    else:
                        suffix = int(last)
                        if suffix <= 0:
                            raise ValueError('range')
                        start = max(0, total - suffix)
                    status = 206
                except ValueError:
                    status = 416
            size = max(0, end - start + 1) if status != 416 else 0
            try:
                self.send_response(status)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Cache-Control', 'private, max-age=31536000, immutable')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(size))
                if status == 206:
                    self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
                elif status == 416:
                    self.send_header('Content-Range', f'bytes */{total}')
                self.end_headers()
                if self.command == 'HEAD' or status == 416:
                    return
                video_file.seek(start)
                while size:
                    chunk = video_file.read(min(64 * 1024, size))
                    if not chunk:
                        self.close_connection = True
                        break
                    self.wfile.write(chunk)
                    size -= len(chunk)
            except CLIENT_DISCONNECT_ERRORS:
                self._close_after_disconnect()
        return
    from tatai.core.image_preview import maybe_optimize_remote_image
    is_remote = self.current_principal().kind in {'remote_device', 'share_guest'}
    out_data, out_type = maybe_optimize_remote_image(image, content_type, remote=is_remote)
    self.send_cached_bytes(out_data, out_type, cache='private, max-age=31536000, immutable')


def get_followup(self, path, match):
    sid = match.group(1)
    public, outbox, known = self._session_followup_payload(sid)
    if not known:
        self.send_json(404, {'error': 'task not observed'})
        return
    queued = public.get('queued_messages') if isinstance(public, dict) else None
    self.send_json(200, {
        'followup': public,
        'queued_messages': queued if queued is not None else self._public_queued_messages(sid),
        'outbox': outbox,
    })


def _antigravity_pending_desktop_question(server, sid, task, tpath_hint=None):
    if not isinstance(task, dict) or task.get('provider') != 'antigravity':
        return None
    if task.get('status') != 'running' and not task.get('desktop_awaiting_question'):
        return None
    inflight = hook_protocol.in_flight_question_registry(server)
    if inflight.get(sid) is not None:
        return None
    state = _board_state(server)
    fstate = _board_dict(state, 'followups').get(sid)
    if not isinstance(fstate, dict):
        fstate = {}
    if _is_cli_runner(fstate.get('bridge')) and fstate.get('status') in {'starting', 'running', 'waiting_relay'}:
        return None
    tpath = tpath_hint or _board_dict(state, 'antigravity_transcripts').get(sid)
    if not tpath:
        native = task.get('native_session_id')
        if native:
            tpath = antigravity_sessions.find_transcript(native)
    pending_q = antigravity_sessions.pending_desktop_question(tpath) if tpath else None
    # The hook may have reserved or opened the live question during the transcript read.
    if (pending_q is not None and (
        pending_q.get('step_index') == task.get('answered_desktop_question_step')
        or inflight.get(sid) is not None
        or _pending_wait_questions(state.get('antigravity_waits'), sid)
    )):
        return None
    return pending_q


def _can_continue_antigravity_desktop_question(server, task, tpath_hint=None, *, probe_app=True):
    if probe_app and antigravity_desktop_bridge_ready(server, task.get('native_session_id')):
        return True
    try:
        return bool(antigravity_launch.resolve_agy())
    except Exception:
        return False


def _snapshot_question_sources(server, sids):
    """Capture lookup inputs under board.lock so transcript and IPC reads can run outside it."""
    state = _board_state(server)
    transcripts = _board_dict(state, 'antigravity_transcripts')
    followups = _board_dict(state, 'followups')
    return {
        sid: (
            dict(server.sessions[sid]),
            (followups.get(sid) if isinstance(followups.get(sid), dict) else {}).get('bridge'),
            transcripts.get(sid),
        )
        for sid in sids if sid in server.sessions
    }


def _build_session_questions_for_sid(server, sid, task_snap, bridge, tpath_hint, *, probe_native=False):
    """Return the question endpoint payload and the first hook ticket's deadline."""
    provider = task_snap.get('provider') or 'codex'
    state = _board_state(server)
    if provider in ('claude', 'antigravity'):
        if provider == 'claude':
            tickets = _pending_wait_questions(state.get('claude_waits'), sid)
            groups = [claude_queue.question_group(ticket) for ticket in tickets]
        else:
            tickets = _pending_wait_questions(state.get('antigravity_waits'), sid)
            groups = [antigravity_queue.question_group(ticket) for ticket in tickets]
            if not groups and (task_snap.get('status') == 'running' or task_snap.get('desktop_awaiting_question')):
                pending = _antigravity_pending_desktop_question(server, sid, task_snap, tpath_hint)
                if pending:
                    qid = f"desktop-{pending['step_index']}"
                    group = antigravity_queue.question_group({'id': qid, 'detail': pending})
                    native_id = task_snap.get('native_session_id')
                    title, archived = antigravity_hook_dispatch.annotation_info(native_id)
                    mode = None
                    if antigravity_desktop_bridge_ready(server, native_id):
                        mode = 'app_direct'
                    elif _can_continue_antigravity_desktop_question(server, task_snap, probe_app=False):
                        mode = 'cli'
                    group.update(
                        desktop_only=True, can_continue_from_board=mode is not None,
                        desktop_continue_mode=mode, native_session_id=native_id,
                        app_title=title, app_archived=archived,
                    )
                    if mode is None and archived:
                        schedule_unhide_background_conversation(native_id)
                    groups = [group]
        return {'connected': True, 'pending': groups}, tickets[0]['deadline'] if tickets else None

    bridge_groups = _pending_bridge_questions(bridge)
    if bridge_groups:
        return {'connected': True, 'pending': bridge_groups}, None

    # Codex's desktop fallback can request a full IPC snapshot. Only probe it in the
    # list for a session already flagged as waiting or seen with a pending question.
    questions = state.get('questions')
    if not probe_native and provider == 'codex':
        probe_native = bool(task_snap.get('needs_input') or task_snap.get('awaiting_question')
                            or task_snap.get('awaiting') == 'question')
        if not probe_native:
            cache = getattr(questions, 'cache', None) if questions is not None else None
            cached = cache.get(sid) if isinstance(cache, dict) else None
            probe_native = bool(cached and isinstance(cached, tuple) and len(cached) > 1
                                and isinstance(cached[1], dict) and cached[1].get('pending'))
    if probe_native and questions is not None and callable(getattr(questions, 'get', None)):
        res = questions.get(sid)
        return (res if isinstance(res, dict) else None), None
    return None, None


def _find_session_questions(server, sids, sources, *, routing_sid=None):
    primary_sid = sids[0]
    primary_data = None
    for sid in sids:
        if sid in sources:
            data, deadline = _build_session_questions_for_sid(server, sid, *sources[sid])
            if data and data.get('pending'):
                if routing_sid is not None and sid != routing_sid:
                    # Desktop step indices are local to a transcript. Bind the
                    # card to its Worker so a slot change cannot submit to a sibling.
                    for group in data['pending']:
                        if group.get('desktop_only'):
                            group['id'] = f"{group['id']}:{sid}"
                            group['turn_id'] = group['id']
                return sid, data, deadline
            if sid == primary_sid:
                primary_data = data
    return primary_sid, primary_data, None


def _apply_session_questions(task, data, deadline, *, include_questions):
    from tatai.core import teams

    groups = (data or {}).get('pending')
    if groups:
        first = groups[0]
        task.update(awaiting='question', awaiting_ticket=first['id'], needs_input=True)
        if deadline is not None:
            task['awaiting_deadline'] = deadline
        if first.get('desktop_only'):
            task['desktop_awaiting_question'] = True
        else:
            task.pop('desktop_awaiting_question', None)
        if include_questions:
            task.update(pending_questions=groups, questions_connected=bool(data.get('connected')))
    elif task.get('status') == 'running' and task.get('desktop_awaiting_question'):
        task.update(awaiting='question', needs_input=True)
    elif task.get('provider') == 'antigravity' and not task.get('is_repo_integrator'):
        if not teams.checkpoint_requires_human((task.get('team') or {}).get('checkpoint')):
            task['needs_input'] = False
        task.pop('desktop_awaiting_question', None)


def _question_sids_for_session(session_id, *, team_ids=None, single_targets=None, team_summaries=None):
    from tatai.core import teams
    is_team = (session_id in team_ids) if team_ids is not None else teams.is_team_session(session_id)
    if is_team:
        if team_summaries is not None:
            entry = team_summaries.get(session_id) or {}
            state = entry.get('public') or {}
            worker_sids = entry.get('worker_sids', ())
        else:
            info = teams.get_team_session(session_id) or {}
            state = info.get('state') or {}
            worker_sids = _team_worker_sids(info.get('workers'))
        primary_sid = state.get('active_worker_sid') or session_id
        return _team_question_sids(session_id, primary_sid, _team_active_worker_pairs(state), worker_sids)
    if single_targets is not None:
        return [single_targets.get(session_id) or session_id]
    return [teams.question_session_id(session_id)]


def _integrator_row_for_questions(handler, session_id):
    if handler.current_principal().kind == 'share_guest':
        return None
    return worktree_integrator.integrator_row(handler.server, session_id)


def _session_question_sources(self, session_id):
    is_guest = self.current_principal().kind == 'share_guest'
    integrator = _integrator_row_for_questions(self, session_id)
    if integrator is not None:
        active_sid = worktree_integrator.active_run_session_id(integrator)
        if not active_sid:
            return [], {}
        sids = list(dict.fromkeys([active_sid, *_question_sids_for_session(active_sid)]))
    elif not is_guest:
        sids = _question_sids_for_session(session_id)
    else:
        from tatai.core import teams
        sids = [teams.question_session_id(session_id)]
    with self.server.lock:
        sources = _snapshot_question_sources(self.server, sids)
    return sids, sources


def _send_cached_claude_questions(handler, session_id, source):
    from tatai.web.handler import BaseHandler

    if (getattr(type(handler), 'send_json', None) is not BaseHandler.send_json
            or 'send_json' in vars(handler) or not hasattr(handler, 'headers')):
        return False
    task, _, _ = source
    if task.get('provider') != 'claude':
        return False
    tickets = _pending_wait_questions(_board_state(handler.server).get('claude_waits'), session_id)
    # last_poll changes on every wait request and is not exposed in a question card.
    stamp = tuple((ticket['id'], deepcopy(ticket['detail'])) for ticket in tickets)
    cache = vars(handler.server).setdefault('_claude_question_responses', OrderedDict())
    lock = vars(handler.server).setdefault('_claude_question_response_lock', threading.Lock())
    with lock:
        cached = cache.get(session_id)
        if cached is not None and cached[0] == stamp:
            encoded, etag = cached[1:]
        else:
            payload = {'connected': True, 'pending': [claude_queue.question_group(ticket) for ticket in tickets]}
            encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            etag = f'"{sha256(encoded).hexdigest()[:24]}"'
            cache[session_id] = (stamp, encoded, etag)
            cache.move_to_end(session_id)
            if len(cache) > 128:
                cache.popitem(last=False)
    _send_encoded_json_bytes(handler, encoded, etag)
    return True


def _session_questions(self, session_id, *, snapshot=None):
    sids, sources = snapshot if snapshot is not None else _session_question_sources(self, session_id)
    if not sids:
        if _integrator_row_for_questions(self, session_id) is not None:
            return {'connected': True, 'pending': []}
        return None
    sid, data, _ = _find_session_questions(self.server, sids, sources, routing_sid=session_id)
    if data is None and sid in sources:
        data, _ = _build_session_questions_for_sid(self.server, sid, *sources[sid], probe_native=True)
    if data is None and _integrator_row_for_questions(self, session_id) is not None:
        return {'connected': True, 'pending': []}
    return data


def get_questions(self, path, match):
    session_id = match.group(1)
    snapshot = _session_question_sources(self, session_id)
    sids, sources = snapshot
    if len(sids) == 1 and sids[0] in sources and _send_cached_claude_questions(self, sids[0], sources[sids[0]]):
        return
    data = _session_questions(self, session_id, snapshot=snapshot)
    if data is None:
        self.send_json(404, {'error': 'task not observed'})
        return
    self.send_json(200, data)


def get_file_preview(self, path, match):
    self.handle_file_preview(match.group(1))


def get_file_raw(self, path, match):
    self.handle_file_raw(match.group(1))


def post_hook(self, path, match):
    self.handle_hook()


def post_board_hooks(self, path, match):
    self.handle_board_hook()


def post_trae_hooks(self, path, match):
    self.handle_trae_hook()


def post_claude_hooks(self, path, match):
    self.handle_claude_hook()


def post_claude_hooks_wait(self, path, match):
    self.handle_claude_wait()


def post_antigravity_hooks(self, path, match):
    self.handle_antigravity_hook()


def post_antigravity_hooks_wait(self, path, match):
    self.handle_antigravity_wait()


def post_antigravity_sidecar_poll(self, path, match):
    self.handle_antigravity_sidecar_poll()


def post_antigravity_sidecar_complete(self, path, match):
    self.handle_antigravity_sidecar_complete()


def post_antigravity_transport(self, path, match):
    self.handle_set_antigravity_transport()


def post_threads(self, path, match):
    try:
        payload = self.read_browser_json(MAX_PROMPT_BODY)
        if not isinstance(payload, dict):
            raise ValueError('payload')
        strip_internal_dispatch_fields(payload)
        if 'output_carrier' in payload:
            payload['output_carrier'] = normalize_output_carrier(payload.get('output_carrier'))
        resolve_thread_dispatch(self, payload)
        mode = payload.get('worktree_mode', 'auto')
        if mode not in ('direct', 'worktree', 'wait_main', 'auto', 'readonly_main'):
            raise ValueError('worktree_mode')
    except PermissionError:
        self.send_json(403, {'error': 'origin'})
        return
    except (ValueError, TypeError, AttributeError):
        self.send_json(400, {'error': '无效的项目或任务内容'})
        return
    if mode == 'readonly_main' and (payload.get('newFolder') or payload.get('chat') is True):
        self.send_json(400, {'error': '请选择已有的 Git 主仓目录'})
        return
    if mode == 'readonly_main' and payload.get('host') in (None, 'codex', 'local'):
        # Use the same Codex handler for the first turn and its reference validation.
        payload['host'] = 'codex_cli'
    if mode == 'direct' and payload.get('worktree_remember_pref') in (None, False):
        self.launch_thread(payload)
    else:
        self.send_json(*worktree.WorktreeLaunch(self.server, payload).run(self))


def post_upload(self, path, match):
    self.handle_image_upload(match.group(1))


def post_draft_upload(self, path, match):
    self.handle_image_upload(match.group(1), draft=True)


def post_followup(self, path, match):
    from tatai.core import teams
    sid = match.group(1)
    if worktree_integrator.integrator_row(self.server, sid):
        if self.current_principal().kind == 'share_guest':
            self.send_json(403, {'error': '访客无权操作集成与发布'})
            return
        try:
            if '?' in self.path:
                raise worktree.WorktreeRequestError('该接口不接受查询参数')
            payload = self.read_browser_json(MAX_PROMPT_BODY)
            if not isinstance(payload, dict):
                raise ValueError('payload')
            if payload.get('referenced_sessions'):
                raise worktree.WorktreeRequestError('主仓排查不支持引用其他会话')
            status, body = worktree_integrator.handle_followup(self.server, sid, payload)
            if status == 202:
                provenance = self._resolve_followup_provenance(payload)
                if provenance['provenance_verified'] is True:
                    self._record_verified_human_input(sid, payload.get('client_request_id') or str(uuid.uuid4()),
                                                      (payload.get('prompt') or '').strip(), provenance)
        except worktree.WorktreeRequestError as exc:
            self.send_json(exc.status, exc.body)
            return
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError):
            self.send_json(400, {'error': 'invalid json'})
            return
        self.send_json(status, body)
        return
    target = teams.resolve_single_model_target(sid)
    self.handle_followup(sid)
    if target and target != sid:
        self.server.bump_event_seq()


def post_interrupt(self, path, match):
    from tatai.core import teams
    sid = match.group(1)
    row, batch = worktree_integrator.stop_target(self.server, sid)
    if row:
        if self.current_principal().kind == 'share_guest':
            self.send_json(403, {'error': '访客无权停止主干部署'})
            return
        if not batch or not batch['run_session_id']:
            self.send_json(409, {'error': '当前没有可停止的部署回合'})
            return
        if not worktree_integrator.reserve_stop(self.server, batch):
            self.send_json(409, {'error': '正在写入部署验收结果，请稍后刷新'})
            return
        send = self.send_json

        def send_with_receipt(status, body):
            if 200 <= status < 300 and body.get('ok') and not body.get('canceled'):
                worktree_integrator.stopped(self.server, row, batch)
            send(status, body)

        self.send_json = send_with_receipt
        try:
            self.handle_interrupt(batch['run_session_id'])
        finally:
            self.send_json = send
            worktree_integrator.release_stop(self.server, batch)
        return
    target = teams.resolve_single_model_target(sid)
    self.handle_interrupt(sid)
    if target and target != sid:
        self.server.bump_event_seq()


def post_confirmation_resolve(self, path, match):
    self.handle_confirmation_resolve(match.group(1))


def post_approval(self, path, match):
    self.handle_approval(match.group(1))


def post_questions(self, path, match):
    from tatai.core import teams
    sid = match.group(1)
    target = teams.resolve_single_model_target(sid)
    answer_sid = sid
    self._routed_antigravity_desktop_question = False
    integrator = _integrator_row_for_questions(self, sid)
    if self.current_principal().kind != 'share_guest' and (integrator is not None or teams.is_team_session(sid)):
        sids, sources = _session_question_sources(self, sid)
        if sids:
            answer_sid, q_data, _ = _find_session_questions(self.server, sids, sources)
            if not (q_data and q_data.get('pending')):
                disconnected_codex_sid = None
                for cand_sid in sids:
                    source = sources.get(cand_sid)
                    if source is None:
                        continue
                    task = source[0]
                    team_state = ((teams.get_team_session(cand_sid) or {}).get('state') or {}) \
                        if teams.is_team_session(cand_sid) else {}
                    if ((task.get('provider') or 'codex') != 'codex'
                            or task.get('is_team_root') or team_state.get('virtual_root')
                            or task.get('is_team_worker') or task.get('endpoint') == 'codex_cli'):
                        continue
                    probed, _ = _build_session_questions_for_sid(
                        self.server, cand_sid, *source, probe_native=True,
                    )
                    if probed and probed.get('pending'):
                        answer_sid = cand_sid
                        break
                    if probed and probed.get('connected') is False:
                        disconnected_codex_sid = cand_sid
                else:
                    if disconnected_codex_sid is not None:
                        self.handle_question_answer(disconnected_codex_sid)
                        return
                    if getattr(self, 'headers', None) is not None and not self.valid_write_origin():
                        self.send_json(403, {'error': 'origin'})
                        return
                    self.send_json(409, {'error': '此问题已回答或已过期，请刷新看板', 'stale': True})
                    return
            self._routed_antigravity_desktop_question = answer_sid != sid
        elif integrator is not None:
            if getattr(self, 'headers', None) is not None and not self.valid_write_origin():
                self.send_json(403, {'error': 'origin'})
                return
            self.send_json(409, {'error': '此问题已回答或已过期，请刷新看板', 'stale': True})
            return
    self.handle_question_answer(answer_sid)
    if (target and target != sid) or answer_sid != sid:
        self.server.bump_event_seq()
    notify = getattr(self.server, 'notify_feishu_question_answered', None)
    if callable(notify):
        for notify_sid in dict.fromkeys((sid, answer_sid)):
            try:
                notify(notify_sid)
            except Exception:
                pass


def post_read(self, path, match):
    sid = match.group(1)
    try:
        payload = self.read_browser_json(1024)
        if isinstance(payload, dict) and 'custom_title' in payload:
            known, custom_title, auto_title = set_custom_session_title(self.server, sid, payload['custom_title'])
            if not known:
                self.send_json(404, {'error': 'task not observed'})
                return
            if payload.get('mark_read', True) is not False:
                self.server.mark_read(sid)
                worktree.mark_deploy_children_read(self.server, sid)
            self.send_json(200, {'ok': True, 'title': custom_title or auto_title,
                                 'custom_title': custom_title, 'auto_title': auto_title})
            return
        known = worktree_integrator.mark_read(self.server, sid) or self.server.mark_read(sid)
        if known:
            worktree.mark_deploy_children_read(self.server, sid)
    except PermissionError:
        self.send_json(403, {'error': 'origin'})
        return
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        self.send_json(400, {'error': 'invalid request'})
        return
    self.send_json(200 if known else 404, {'ok': True} if known else {'error': 'task not observed'})


def post_viewed(self, path, match):
    sid = match.group(1)
    try:
        payload = self.read_browser_json(1024)
        if not isinstance(payload, dict):
            raise ValueError('expected object')
        expected_stamp = payload.get('content_stamp')
        if expected_stamp is not None and not isinstance(expected_stamp, str):
            raise ValueError('expected content stamp string')
        expected_stamp = expected_stamp or None
        result = self.server.mark_viewed_detail(sid, expected_stamp=expected_stamp)
        if result is None:
            result = worktree_integrator.mark_viewed_detail(self.server, sid, expected_stamp=expected_stamp)
    except PermissionError:
        self.send_json(403, {'error': 'origin'})
        return
    except (OSError, ValueError, TypeError):
        self.send_json(400, {'error': 'invalid request'})
        return
    self.send_json(200 if result is not None else 404,
                   result if result is not None else {'error': 'task not observed'})


def post_archive(self, path, match):
    self.handle_archive(match.group(1))


def post_pin(self, path, match):
    self.handle_pin_session(match.group(1))


def post_title(self, path, match):
    self.handle_title(match.group(1))


def post_session_topic(self, path, match):
    self.handle_session_topic(match.group(1))


def put_session_topic(self, path, match):
    self.handle_session_topic(match.group(1))


def get_session_team(self, path, match):
    self.handle_get_session_team(match.group(1))


def get_session_team_trace(self, path, match):
    self.handle_get_session_team_trace(match.group(1))


def post_session_team(self, path, match):
    sid = match.group(1)
    if worktree.main_readonly_root(self.server, sid):
        self.send_json(409, {'error': worktree.worktree_guard.MAIN_READONLY_REASON})
        return
    self.handle_session_team_action(sid)


def get_teams_catalog(self, path, match):
    self.handle_get_teams_catalog()


def _effectiveness_schedule_status(runtime_root, data_dir=None):
    from tatai.core.orchestration import effectiveness

    recommended = effectiveness.build_recommended_schedule_spec(
        runtime_root, data_dir=paths.DATA_DIR if data_dir is None else data_dir,
    )
    matched = None
    try:
        jobs = schedule_store.list_jobs(job_kind='schedule') or []
    except Exception:
        jobs = []
    for job in jobs:
        if job.get('target_kind') != 'script_check':
            continue
        name = str(job.get('name') or '').strip()
        if name == effectiveness.WEEKLY_SCHEDULE_NAME:
            matched = job
            break
        if matched is None and '实效' in name and job.get('schedule_kind') == 'cron':
            matched = job
    return {
        'enabled': bool(matched and matched.get('enabled') and matched.get('status') == 'active'),
        'job_id': matched.get('job_id') if matched else None,
        'name': matched.get('name') if matched else None,
        'status': matched.get('status') if matched else None,
        'cron': matched.get('cron_expr') if matched else None,
        'next_run_at': matched.get('next_run_at') if matched else None,
        'last_run_at': matched.get('last_run_at') if matched else None,
        'last_status': (matched.get('last_run_status') or matched.get('last_status')) if matched else None,
        'recommended_schedule': recommended,
    }


def get_teams_effectiveness(self, path, match):
    from tatai.core.orchestration import effectiveness

    principal_fn = getattr(self, 'current_principal', None)
    principal = principal_fn() if callable(principal_fn) else getattr(self, '_principal', None)
    if principal is not None and getattr(principal, 'kind', '') == 'share_guest':
        self.send_json(403, {'ok': False, 'error': 'forbidden'})
        return

    query = parse_qs(urlsplit(getattr(self, 'path', path)).query)
    raw_window = (query.get('window_days') or [None])[0]
    window_days = effectiveness.DEFAULT_WINDOW_DAYS
    if raw_window is not None and raw_window != '':
        try:
            window_days = int(raw_window)
        except (TypeError, ValueError):
            self.send_json(400, {'ok': False, 'error': 'invalid window_days'})
            return
        if not (1 <= window_days <= effectiveness.MAX_WINDOW_DAYS):
            self.send_json(400, {'ok': False, 'error': 'invalid window_days'})
            return

    raw_split = (query.get('split_at') or [None])[0]
    split_at = None
    if raw_split is not None and raw_split != '':
        try:
            split_at = float(raw_split)
        except (TypeError, ValueError):
            self.send_json(400, {'ok': False, 'error': 'invalid split_at'})
            return
        if not (split_at > 0.0 and split_at == split_at and split_at < float('inf')):
            self.send_json(400, {'ok': False, 'error': 'invalid split_at'})
            return

    raw_preset = (query.get('preset') or [None])[0]
    preset = raw_preset.strip() if isinstance(raw_preset, str) and raw_preset.strip() else None
    if preset is not None and len(preset) > 64:
        self.send_json(400, {'ok': False, 'error': 'invalid preset'})
        return

    try:
        report = effectiveness.build_effectiveness_report(
            data_dir=paths.DATA_DIR,
            window_days=window_days,
            split_at=split_at,
            preset=preset,
        )
    except ValueError as exc:
        self.send_json(400, {'ok': False, 'error': str(exc)[:200]})
        return
    except Exception as exc:
        self.send_json(503, {'ok': False, 'error': str(exc)[:300]})
        return

    report['schedule_status'] = _effectiveness_schedule_status(paths.ASSETS_DIR.parent, data_dir=paths.DATA_DIR)
    self.send_json(200, report)


def put_teams_catalog(self, path, match):
    self.handle_put_teams_catalog()


def put_confirmation(self, path, match):
    self.handle_confirmation_setting(match.group(1))


def get_permissions(self, path, match):
    self.handle_get_permissions()


def put_permissions(self, path, match):
    self.handle_put_permissions()


def put_session_permission(self, path, match):
    from tatai.core import teams
    sid = match.group(1)
    self.handle_put_session_permission(teams.resolve_single_model_target(sid) or sid)


def post_approvals(self, path, match):
    self.handle_post_approvals()


def get_human_inputs(self, path, match):
    self.handle_get_session_human_inputs(match.group(1))


def get_node_approvals(self, path, match):
    self.handle_node_approvals_list(match.group(1))


def get_node_approval_detail(self, path, match):
    self.handle_node_approval_detail(match.group(1), match.group(2))


def post_node_approvals(self, path, match):
    self.handle_node_approval_create(match.group(1))


def get_node_human_inputs(self, path, match):
    self.handle_node_human_inputs(match.group(1), match.group(2))


def get_approvals(self, path, match):
    self.handle_get_approvals()


def get_approval_detail(self, path, match):
    self.handle_get_approval_detail(match.group(1))


def post_approval_decide(self, path, match):
    self.handle_post_approval_decide(match.group(1))


def post_approval_sync(self, path, match):
    self.handle_post_approval_sync(match.group(1))


def get_auth_bootstrap(self, path, match):
    auth = getattr(self.server, 'auth', None)
    if auth is None:
        self.send_json(503, {'error': 'auth_unavailable', 'message': '本机鉴权服务尚未就绪'})
        return
    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
    next_override = None
    if 'next' in query:
        next_values = query['next']
        if len(next_values) != 1:
            self.send_bytes(
                400,
                bootstrap_error_html('跳转地址参数重复或无效，仅允许站内相对路径。').encode('utf-8'),
                'text/html; charset=utf-8',
            )
            return
        try:
            next_override = validate_next_path(next_values[0])
        except ValueError:
            self.send_bytes(
                400,
                bootstrap_error_html('跳转地址无效，仅允许站内相对路径。').encode('utf-8'),
                'text/html; charset=utf-8',
            )
            return
    ticket_values = query.get('ticket') or []
    ticket = ticket_values[0] if len(ticket_values) == 1 else ''
    ticket_next = auth.consume_bootstrap_ticket(ticket)
    if ticket_next is None:
        self.send_bytes(
            403,
            bootstrap_error_html('一次性引导链接无效、已过期或已使用，请从菜单栏点击「打开看板」，或在本机命令行重新获取链接。').encode('utf-8'),
            'text/html; charset=utf-8',
        )
        return
    destination = next_override if next_override is not None else ticket_next
    self.send_response(302)
    self.send_header('Location', destination)
    self.send_header('Set-Cookie', auth.session_cookie_header())
    self.send_header('Cache-Control', 'no-store')
    self.send_header('Referrer-Policy', 'no-referrer')
    self.send_header('X-Content-Type-Options', 'nosniff')
    self.send_header('Content-Length', '0')
    self.end_headers()


def post_auth_bootstrap_ticket(self, path, match):
    if not self.valid_local_tool():
        self.send_json(403, {'error': 'forbidden', 'message': '仅允许本机受信任工具申请一次性引导链接'})
        return
    auth = getattr(self.server, 'auth', None)
    if auth is None:
        self.send_json(503, {'error': 'auth_unavailable', 'message': '本机鉴权服务尚未就绪'})
        return
    try:
        raw_length = self.headers.get('Content-Length')
        length = int(raw_length) if raw_length is not None and raw_length != '' else 0
        if length < 0 or length > 4096:
            raise ValueError('length')
        if length == 0:
            payload = {}
        else:
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise ValueError('content type')
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError('payload')
        next_path = payload.get('next', payload.get('next_path', '/'))
        ttl = payload.get('ttl', DEFAULT_BOOTSTRAP_TTL)
        ticket = auth.issue_bootstrap_ticket(ttl=ttl, next_path=next_path)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        self.send_json(400, {'error': 'invalid_request', 'message': str(exc)[:200]})
        return
    port = getattr(self.server, 'server_port', None) or paths.PORT
    expires_in = int(ttl) if isinstance(ttl, int) or (isinstance(ttl, float) and ttl.is_integer()) else ttl
    self.send_json(200, {'ok': True, 'url': auth.bootstrap_url(ticket, host=paths.HOST, port=port), 'expires_in': expires_in})


def get_remote_status(self, path, match):
    self.handle_remote_status()


def get_remote_settings(self, path, match):
    self.handle_remote_settings_get()


def put_remote_settings(self, path, match):
    self.handle_remote_settings_put()


def get_remote_pairing(self, path, match):
    self.handle_remote_pairing_get()


def post_remote_pairing(self, path, match):
    self.handle_remote_pairing_create()


def post_remote_pairing_cancel(self, path, match):
    self.handle_remote_pairing_cancel()


def get_remote_pairing_requests(self, path, match):
    self.handle_remote_pairing_requests()


def post_remote_pairing_confirm(self, path, match):
    self.handle_remote_pairing_confirm(match.group(1))


def post_remote_pairing_reject(self, path, match):
    self.handle_remote_pairing_reject(match.group(1))


def get_remote_devices(self, path, match):
    self.handle_remote_devices_list()


def post_remote_device_rename(self, path, match):
    self.handle_remote_device_rename(match.group(1))


def post_remote_device_revoke(self, path, match):
    self.handle_remote_device_revoke(match.group(1))


def post_remote_identity_reset(self, path, match):
    self.handle_remote_identity_reset()


def post_remote_reconnect(self, path, match):
    self.handle_remote_reconnect()


def get_peers(self, path, match):
    self.handle_peers_list()


def post_peers_viewer(self, path, match):
    self.handle_peers_viewer()


def post_peers_bind(self, path, match):
    self.handle_peers_bind()


def post_peer_rename(self, path, match):
    self.handle_peer_rename(match.group(1))


def post_peer_remove(self, path, match):
    self.handle_peer_remove(match.group(1))


def post_peer_reconnect(self, path, match):
    self.handle_peer_reconnect(match.group(1))


def get_peer_proxy(self, path, match):
    self.handle_peer_proxy('GET', match.group(1), match.group(2))


def get_namespaced_messages(self, path, match):
    self.handle_node_messages(match.group(1), match.group(2))


def get_node_health(self, path, match):
    self.handle_node_health(match.group(1))


def get_node_messages(self, path, match):
    self.handle_node_messages(match.group(1), match.group(2))


def post_node_followup(self, path, match):
    self.handle_node_followup(match.group(1), match.group(2))


def post_peer_proxy(self, path, match):
    self.handle_peer_proxy('POST', match.group(1), match.group(2))


def put_peer_proxy(self, path, match):
    self.handle_peer_proxy('PUT', match.group(1), match.group(2))


def get_shares(self, path, match):
    self.handle_list_shares()


def post_session_shares(self, path, match):
    self.handle_create_share(match.group(1))


def post_share_revoke(self, path, match):
    self.handle_revoke_share(match.group(1))


def get_share_session(self, path, match):
    self.handle_guest_share_session()


def get_feishu_status(self, path, match):
    self.handle_feishu_status()


def get_feishu_settings(self, path, match):
    self.handle_feishu_settings_get()


def put_feishu_settings(self, path, match):
    self.handle_feishu_settings_put()


def post_feishu_test_token(self, path, match):
    self.handle_feishu_test_token()


def post_feishu_test_card(self, path, match):
    self.handle_feishu_test_card()


def post_feishu_reconnect(self, path, match):
    self.handle_feishu_reconnect()


def post_feishu_bind_code(self, path, match):
    self.handle_feishu_bind_code()


def post_feishu_bind_target(self, path, match):
    self.handle_feishu_bind_target()


def post_feishu_unbind(self, path, match):
    self.handle_feishu_unbind()


def get_admin_health(self, path, match):
    self.handle_admin_health()


def post_admin_host_install(self, path, match):
    self.handle_admin_host_install(match.group(1))


def post_admin_host_uninstall(self, path, match):
    self.handle_admin_host_uninstall(match.group(1))


def post_admin_host_repair(self, path, match):
    self.handle_admin_host_repair(match.group(1))


def get_admin_storage(self, path, match):
    self.handle_admin_storage_get()


def post_admin_storage_prune(self, path, match):
    self.handle_admin_storage_prune()


def post_admin_storage_clear(self, path, match):
    self.handle_admin_storage_clear()


def get_admin_app_prefs(self, path, match):
    self.handle_admin_app_prefs_get()


def put_admin_app_prefs(self, path, match):
    self.handle_admin_app_prefs_put()


def get_admin_update(self, path, match):
    self.handle_admin_update_get()


def post_admin_update_check(self, path, match):
    self.handle_admin_update_check()


def post_admin_update_apply(self, path, match):
    self.handle_admin_update_apply()


def put_admin_update_settings(self, path, match):
    self.handle_admin_update_settings_put()


def route(handler, routes, path):
    """Run the first route whose test accepts `path`, as the old if/elif chain did; 404 when none does.

    A test returns its regular expression match, or a truth value for exact paths; the route receives it
    as `match`."""
    for test, target in routes:
        match = test(path)
        if match:
            target(handler, path, match)
            return
    handler.send_error(404)


def get_session_settlement(self, path, match):
    from tatai.core import session_settlement
    sid = match.group(1)
    qs = parse_qs(urlsplit(self.path).query, keep_blank_values=False)
    delivery_job_id = (qs.get('delivery_job_id') or [None])[0]
    if delivery_job_id is not None and not re.fullmatch(r'sched_[0-9a-f]{12}', delivery_job_id):
        return self.send_json(400, {'error': '无效的 delivery_job_id'})
    wait_for_deploy = (qs.get('wait_for_deploy') or ['1'])[0].lower() not in ('0', 'false', 'no')
    wait_for_watches = (qs.get('wait_for_watches') or ['1'])[0].lower() not in ('0', 'false', 'no')
    raw_settle = (qs.get('settle_seconds') or ['0'])[0]
    try:
        settle_seconds = int(raw_settle)
        if not 0 <= settle_seconds <= 300:
            raise ValueError
    except ValueError:
        return self.send_json(400, {'error': 'settle_seconds 必须是 0–300 的整数'})
    snapshot = session_settlement.evaluate_session_settlement(
        self.server,
        sid,
        delivery_job_id=delivery_job_id,
        wait_for_deploy=wait_for_deploy,
        wait_for_watches=wait_for_watches,
        settle_seconds=settle_seconds,
    )
    self.send_json(200, {'ok': True, 'settlement': snapshot})


def get_team_control_tools(self, path, match):
    from tatai.web.handlers.teams import get_control_tools
    get_control_tools(self, path, match)


def post_team_control_invoke(self, path, match):
    from tatai.web.handlers.teams import invoke_control_tool
    invoke_control_tool(self, path, match)


def post_approval_create(self, path, match):
    self.handle_post_approval_create()


def get_human_inputs(self, path, match):
    self.handle_get_human_inputs(match.group(1))


def post_node_approval_create(self, path, match):
    self.handle_node_approval_create(match.group(1))


def get_node_approval_detail(self, path, match):
    self.handle_node_approval_detail(match.group(1), match.group(2))


def post_node_approval_decide(self, path, match):
    self.handle_node_approval_decide(match.group(1), match.group(2))


def post_node_approval_sync(self, path, match):
    self.handle_node_approval_sync(match.group(1), match.group(2))


def get_node_human_inputs(self, path, match):
    self.handle_node_human_inputs(match.group(1), match.group(2))

GET_ROUTES = [
    *CAPABILITY_GET_ROUTES,
    *EXTENSION_PANEL_GET_ROUTES,
    (lambda path: path == '/api/schedules', ScheduleHandlers.get_schedule_jobs),
    (lambda path: path == '/api/schedules/runs', ScheduleHandlers.get_schedule_runs),
    (SCHEDULE_RUNS_PATH_RE.fullmatch, ScheduleHandlers.get_schedule_runs),
    (SCHEDULE_PATH_RE.fullmatch, ScheduleHandlers.get_schedule_job),
    (lambda path: path == '/api/worktrees', worktree.get_worktrees),
    (lambda path: path == '/api/worktrees/post-deploy-verify', worktree.get_post_deploy_verify),
    (lambda path: WORKTREE_GET_PATH_RE.fullmatch(path), worktree.get_session_worktree),
    (lambda path: SESSION_SETTLEMENT_PATH_RE.fullmatch(path), get_session_settlement),
    (lambda path: path == '/' or re.fullmatch('/tasks/[0-9a-f-]{36}', path), get_page),
    (lambda path: path == '/favicon.ico', get_favicon_ico),
    (lambda path: path == '/apple-touch-icon.png', get_apple_touch_icon),
    (lambda path: is_preview_frame_path(path), get_preview_frame),
    (is_mermaid_frame_path, get_mermaid_frame),
    (is_visual_sandbox_path, get_visual_sandbox),
    (lambda path: path == '/assets/mermaid-frame.js', get_mermaid_frame_js),
    (lambda path: path == '/assets/mermaid-frame.css', get_mermaid_frame_css),
    (lambda path: path in VENDOR_SCRIPTS, get_vendor_script),
    (lambda path: path == '/health', get_health),
    (lambda path: path == '/internal/service/activity', get_service_activity),
    (lambda path: path == '/internal/team/control/tools', get_team_control_tools),
    (lambda path: path == '/internal/workflow/session-status', workflow.session_status),
    (lambda path: path == '/api/summary', get_summary),
    (lambda path: path == '/api/hosts', get_hosts),
    (lambda path: path == '/api/permissions', get_permissions),
    (lambda path: path == '/api/approvals', get_approvals),
    (lambda path: HUMAN_INPUTS_PATH_RE.fullmatch(path), get_human_inputs),
    (lambda path: NODE_APPROVALS_RE.fullmatch(path), get_node_approvals),
    (lambda path: NODE_APPROVAL_DETAIL_RE.fullmatch(path), get_node_approval_detail),
    (lambda path: NODE_HUMAN_INPUTS_RE.fullmatch(path), get_node_human_inputs),
    (lambda path: APPROVAL_TICKET_PATH_RE.fullmatch(path), get_approval_detail),
    (lambda path: path == '/api/sessions', get_sessions),
    (lambda path: path == '/api/sessions/search', get_session_search),
    (lambda path: GOALS_SESSION_PATH_RE.fullmatch(path), goals.get_session_goals),
    (lambda path: TEAM_SESSION_PATH_RE.fullmatch(path), get_session_team),
    (lambda path: TEAM_TRACE_PATH_RE.fullmatch(path), get_session_team_trace),
    (lambda path: path == '/api/events', get_events),
    (lambda path: path == '/api/models', get_models),
    (lambda path: CLAUDE_LAUNCH_PATH_RE.fullmatch(path), get_claude_launch),
    (lambda path: ANTIGRAVITY_LAUNCH_PATH_RE.fullmatch(path), get_antigravity_launch),
    (lambda path: path == '/api/folders', get_folders),
    (lambda path: path == '/api/projects', get_projects),
    (lambda path: CONFIRMATION_PATH_RE.fullmatch(path), get_confirmation),
    (lambda path: path in HOST_ICON_APPS, get_host_icon),
    (lambda path: path == '/api/claude-usage-limits', get_claude_usage_limits),
    (lambda path: path == '/api/antigravity-transport', get_antigravity_transport),
    (lambda path: path == '/api/antigravity-usage-limits', get_antigravity_usage_limits),
    (lambda path: path == '/api/usage-limits', get_usage_limits),
    (lambda path: path == '/api/aiden-usage-limits', get_aiden_usage_limits),
    (lambda path: path == '/api/quota-usage', get_quota_usage),
    (lambda path: MESSAGE_PATH_RE.fullmatch(path), get_messages),
    (lambda path: NAMESPACED_MESSAGE_PATH_RE.fullmatch(path), get_namespaced_messages),
    (lambda path: NODE_HEALTH_RE.fullmatch(path), get_node_health),
    (lambda path: NODE_MESSAGES_RE.fullmatch(path), get_node_messages),
    (lambda path: ARCHIVE_BINDING_PATH_RE.fullmatch(path), get_archive_binding),
    (lambda path: IMAGE_PATH_RE.fullmatch(path), get_transcript_image),
    (lambda path: UPLOADED_SERVABLE_PATH_RE.fullmatch(path), get_uploaded_image),
    (lambda path: FOLLOWUP_PATH_RE.fullmatch(path), get_followup),
    (lambda path: QUESTIONS_PATH_RE.fullmatch(path), get_questions),
    (lambda path: FILE_PREVIEW_PATH_RE.fullmatch(path), get_file_preview),
    (lambda path: FILE_RAW_PATH_RE.fullmatch(path), get_file_raw),
    (lambda path: path == '/api/remote/status', get_remote_status),
    (lambda path: path == '/api/remote/settings', get_remote_settings),
    (lambda path: path == '/api/remote/pairing', get_remote_pairing),
    (lambda path: path == '/api/remote/pairing/requests', get_remote_pairing_requests),
    (lambda path: path == '/api/remote/devices', get_remote_devices),
    (lambda path: path == '/api/peers', get_peers),
    (lambda path: path == '/api/ui-preferences', get_ui_preferences),
    (lambda path: PEER_PROXY_RE.fullmatch(path), get_peer_proxy),
    (lambda path: path == '/api/shares', get_shares),
    (lambda path: path == '/api/share/session', get_share_session),
    (lambda path: path == '/api/feishu/status', get_feishu_status),
    (lambda path: path == '/api/feishu/settings', get_feishu_settings),
    (lambda path: path == '/api/teams/catalog', get_teams_catalog),
    (lambda path: path == '/api/teams/effectiveness', get_teams_effectiveness),
    (lambda path: path == '/api/admin/health', get_admin_health),
    (lambda path: path == '/api/admin/storage', get_admin_storage),
    (lambda path: path == '/api/admin/app-prefs', get_admin_app_prefs),
    (lambda path: path == '/api/admin/update', get_admin_update),
    (lambda path: path == '/auth/bootstrap', get_auth_bootstrap),
]


def post_todo_sink_reconcile(self, path, match):
    self.handle_todo_sink_reconcile()


POST_ROUTES = [
    (lambda path: path == '/api/approvals', post_approval_create),
    (lambda path: NODE_APPROVAL_CREATE_RE.fullmatch(path), post_node_approval_create),
    (lambda path: NODE_APPROVAL_DECIDE_RE.fullmatch(path), post_node_approval_decide),
    (lambda path: NODE_APPROVAL_SYNC_RE.fullmatch(path), post_node_approval_sync),
    *CAPABILITY_POST_ROUTES,
    (lambda path: path == '/api/todo-sink/reconcile', post_todo_sink_reconcile),
    *EXTENSION_PANEL_POST_ROUTES,
    (lambda path: path == '/api/schedules/preview', ScheduleHandlers.post_schedule_preview),
    (lambda path: path == '/api/schedules', ScheduleHandlers.post_schedule_job),
    (SCHEDULE_CANCEL_PATH_RE.fullmatch, ScheduleHandlers.post_schedule_cancel_run),
    (SCHEDULE_ACTION_PATH_RE.fullmatch, ScheduleHandlers.post_schedule_action),
    (lambda path: path == '/api/worktrees/preflight', worktree.post_preflight),
    (lambda path: path == '/api/worktrees/preference', worktree.post_preference),
    (lambda path: path == '/api/worktrees/post-deploy-verify', worktree.post_post_deploy_verify),
    (lambda path: path == '/api/worktrees/settings', worktree.post_settings),
    (lambda path: WORKTREE_POST_PATH_RE.fullmatch(path), worktree.post_session_worktree),
    (lambda path: path == '/api/hook', post_hook),
    (lambda path: path == '/internal/board-hooks', post_board_hooks),
    (lambda path: path == '/internal/team/control/invoke', post_team_control_invoke),
    (lambda path: path == '/internal/workflow/trigger', workflow.trigger),
    (lambda path: path == '/internal/trae-hooks', post_trae_hooks),
    (lambda path: path == '/internal/claude-hooks', post_claude_hooks),
    (lambda path: path == '/internal/claude-hooks/wait', post_claude_hooks_wait),
    (lambda path: path == '/internal/antigravity-hooks', post_antigravity_hooks),
    (lambda path: path == '/internal/antigravity-hooks/wait', post_antigravity_hooks_wait),
    (lambda path: path == '/internal/antigravity-sidecar/poll', post_antigravity_sidecar_poll),
    (lambda path: path == '/internal/antigravity-sidecar/complete', post_antigravity_sidecar_complete),
    (lambda path: path == '/api/antigravity-transport', post_antigravity_transport),
    (lambda path: path == '/api/threads', post_threads),
    (lambda path: UPLOAD_PATH_RE.fullmatch(path), post_upload),
    (lambda path: DRAFT_UPLOAD_PATH_RE.fullmatch(path), post_draft_upload),
    (lambda path: FOLLOWUP_PATH_RE.fullmatch(path), post_followup),
    (lambda path: INTERRUPT_PATH_RE.fullmatch(path), post_interrupt),
    (lambda path: CONFIRMATION_RESOLVE_PATH_RE.fullmatch(path), post_confirmation_resolve),
    (lambda path: path == '/api/approvals', post_approvals),
    (lambda path: APPROVAL_DECIDE_PATH_RE.fullmatch(path), post_approval_decide),
    (lambda path: APPROVAL_SYNC_PATH_RE.fullmatch(path), post_approval_sync),
    (lambda path: APPROVAL_PATH_RE.fullmatch(path), post_approval),
    (lambda path: QUESTIONS_PATH_RE.fullmatch(path), post_questions),
    (lambda path: READ_PATH_RE.fullmatch(path), post_read),
    (lambda path: VIEWED_PATH_RE.fullmatch(path), post_viewed),
    (lambda path: ARCHIVE_PATH_RE.fullmatch(path), post_archive),
    (lambda path: PIN_PATH_RE.fullmatch(path), post_pin),
    (lambda path: TITLE_PATH_RE.fullmatch(path), post_title),
    (lambda path: TOPIC_PATH_RE.fullmatch(path), post_session_topic),
    (lambda path: GOALS_SESSION_PATH_RE.fullmatch(path), goals.post_session_goals),
    (lambda path: TEAM_SESSION_PATH_RE.fullmatch(path), post_session_team),
    (lambda path: path == '/api/remote/pairing', post_remote_pairing),
    (lambda path: path == '/api/remote/pairing/cancel', post_remote_pairing_cancel),
    (lambda path: REMOTE_PAIRING_CONFIRM_RE.fullmatch(path), post_remote_pairing_confirm),
    (lambda path: REMOTE_PAIRING_REJECT_RE.fullmatch(path), post_remote_pairing_reject),
    (lambda path: REMOTE_DEVICE_RENAME_RE.fullmatch(path), post_remote_device_rename),
    (lambda path: REMOTE_DEVICE_REVOKE_RE.fullmatch(path), post_remote_device_revoke),
    (lambda path: path == '/api/remote/identity/reset', post_remote_identity_reset),
    (lambda path: path == '/api/remote/reconnect', post_remote_reconnect),
    (lambda path: path == '/api/peers/bind', post_peers_bind),
    (lambda path: path == '/api/peers/viewer', post_peers_viewer),
    (lambda path: path == '/api/ui-preferences', post_ui_preferences),
    (lambda path: PEER_RENAME_RE.fullmatch(path), post_peer_rename),
    (lambda path: PEER_REMOVE_RE.fullmatch(path), post_peer_remove),
    (lambda path: PEER_RECONNECT_RE.fullmatch(path), post_peer_reconnect),
    (lambda path: PEER_PROXY_RE.fullmatch(path), post_peer_proxy),
    (lambda path: NODE_FOLLOWUP_RE.fullmatch(path), post_node_followup),
    (lambda path: SESSION_SHARES_PATH_RE.fullmatch(path), post_session_shares),
    (lambda path: SHARE_REVOKE_PATH_RE.fullmatch(path), post_share_revoke),
    (lambda path: path == '/api/feishu/test-token', post_feishu_test_token),
    (lambda path: path == '/api/feishu/test-card', post_feishu_test_card),
    (lambda path: path == '/api/feishu/reconnect', post_feishu_reconnect),
    (lambda path: path == '/api/feishu/bind-code', post_feishu_bind_code),
    (lambda path: path == '/api/feishu/bind-target', post_feishu_bind_target),
    (lambda path: path == '/api/feishu/unbind', post_feishu_unbind),
    (lambda path: ADMIN_HOST_INSTALL_RE.fullmatch(path), post_admin_host_install),
    (lambda path: ADMIN_HOST_UNINSTALL_RE.fullmatch(path), post_admin_host_uninstall),
    (lambda path: ADMIN_HOST_REPAIR_RE.fullmatch(path), post_admin_host_repair),
    (lambda path: path == '/api/admin/storage/prune', post_admin_storage_prune),
    (lambda path: path == '/api/admin/storage/clear', post_admin_storage_clear),
    (lambda path: path == '/api/admin/update/check', post_admin_update_check),
    (lambda path: path == '/api/admin/update/apply', post_admin_update_apply),
    (lambda path: path == '/internal/update/check', post_internal_update_check),
    (lambda path: path == '/internal/auth/bootstrap-ticket', post_auth_bootstrap_ticket),
]


PUT_ROUTES = [
    *CAPABILITY_PUT_ROUTES,
    (SCHEDULE_PATH_RE.fullmatch, ScheduleHandlers.put_schedule_job),
    (lambda path: path == '/api/permissions', put_permissions),
    (lambda path: SESSION_PERMISSION_PATH_RE.fullmatch(path), put_session_permission),
    (lambda path: TOPIC_PATH_RE.fullmatch(path), put_session_topic),
    (lambda path: CONFIRMATION_PATH_RE.fullmatch(path), put_confirmation),
    (lambda path: path == '/api/remote/settings', put_remote_settings),
    (lambda path: path == '/api/feishu/settings', put_feishu_settings),
    (lambda path: path == '/api/teams/catalog', put_teams_catalog),
    (lambda path: path == '/api/admin/app-prefs', put_admin_app_prefs),
    (lambda path: path == '/api/admin/update/settings', put_admin_update_settings),
    (lambda path: PEER_PROXY_RE.fullmatch(path), put_peer_proxy),
]


_RUNTIME_METRICS_STARTED = time.monotonic()


def get_runtime_metrics(self, path, match):
    principal = self.current_principal()
    if not principal.authenticated or principal.kind not in ('browser', 'local_tool', 'remote_device'):
        self.send_json(403 if principal.authenticated else 401, {'error': 'forbidden'})
        return
    import resource
    import sys
    import threading
    from tatai.core import concurrency, teams
    from tatai.core.transcript_cache import transcript_cache_stats
    from tatai.storage.conn_pool import pool_stats
    import antigravity_sessions
    import app_server_bridge
    def stats(target, method, *args):
        fn = getattr(target, method, None)
        if not callable(fn):
            return {}
        try:
            return fn(*args)
        except Exception:
            return {}
    relay_service = getattr(self.server, 'relay_service', None)
    relay = relay_service() if callable(relay_service) else None
    usage = resource.getrusage(resource.RUSAGE_SELF)
    self.send_json(200, dict(
        pid=os.getpid(), uptime_seconds=max(0, time.monotonic() - _RUNTIME_METRICS_STARTED),
        cpu_time_seconds=usage.ru_utime + usage.ru_stime,
        maxrss_bytes=int(usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024)),
        thread_count=threading.active_count(), sessions_count=len(self.server.sessions),
        caches=dict(transcripts=transcript_cache_stats(self.server), teams=stats(teams, 'cache_stats'),
                    quota=stats(getattr(self.server, 'quota_usage', None), 'memory_stats'),
                    antigravity=stats(antigravity_sessions, 'cache_stats')),
        relay_forward=stats(relay, 'forward_metrics'),
        sqlite_pool=pool_stats(), codex_bridges=stats(app_server_bridge, 'bridge_runtime_stats'),
        aiden_gateway=stats(app_server_bridge, 'aiden_gateway_runtime_status'),
        concurrency_lanes=stats(concurrency, 'concurrency_runtime_stats'),
        concurrency_settings=stats(concurrency, 'concurrency_settings_payload', (getattr(self.server, 'data_dir', None) or paths.DATA_DIR))))


def get_concurrency_settings_route(self, path, match):
    from tatai.core import concurrency
    data_dir = (getattr(self.server, 'data_dir', None) or paths.DATA_DIR)
    self.send_json(200, concurrency.concurrency_settings_payload(data_dir, force_sample=True))


def post_concurrency_settings_route(self, path, match):
    from tatai.core import concurrency
    try:
        payload = self.read_browser_json(2048)
    except PermissionError:
        self.send_json(403, {'error': 'origin'})
        return
    except ValueError as exc:
        self.send_json(400, {'error': str(exc)[:200]})
        return
    if not isinstance(payload, dict):
        self.send_json(400, {'error': '请求体必须是 JSON 对象'})
        return
    perms = getattr(self.server, 'board_permissions', None)
    allow_remote = bool(getattr(perms, 'allow_remote_settings', False)) or bool(
        getattr(self.server, 'allow_remote_settings', False)
    )
    if not self.from_local_browser() and not allow_remote:
        self.send_json(403, {'error': 'forbidden', 'message': '远程设备默认不能修改全局并发设置'})
        return
    data_dir = (getattr(self.server, 'data_dir', None) or paths.DATA_DIR)
    try:
        concurrency.set_concurrency_settings(
            data_dir,
            max_codex_bridges=payload.get('max_codex_bridges') if 'max_codex_bridges' in payload else None,
            max_antigravity_turns=payload.get('max_antigravity_turns') if 'max_antigravity_turns' in payload else None,
            dynamic_enabled=payload.get('dynamic_enabled') if 'dynamic_enabled' in payload else None,
        )
    except ValueError as exc:
        self.send_json(400, {'error': str(exc)[:200]})
        return
    self.send_json(200, concurrency.concurrency_settings_payload(data_dir, force_sample=True))


GET_ROUTES.insert(0, (lambda path: path == '/api/runtime-metrics', get_runtime_metrics))
GET_ROUTES.insert(0, (lambda path: path == '/api/concurrency/settings', get_concurrency_settings_route))
POST_ROUTES.insert(0, (lambda path: path == '/api/concurrency/settings', post_concurrency_settings_route))


def broker_topic_snapshot(server, topic, connector_token, *, device_id=None, share_scope=None):
    """Finite Broker reads reuse the HTTP auth/routing/serialization contracts, without sockets.

    A share channel is never dispatched as owner, including its metadata subrequests.
    """
    from tatai.remote.share_store import UUID_RE
    from tatai.remote.wire import b64url_encode
    from tatai.web.inprocess import dispatch_inprocess

    if share_scope is not None:
        if topic not in {'share:session', 'share:messages', 'share:meta'}:
            raise PermissionError('share topic forbidden')
        sid = share_scope.session_id
        headers = [('X-Tatai-Principal', 'share-guest'),
                   ('X-Tatai-Share-Id', share_scope.share_id_str),
                   ('X-Tatai-Guest-Name', b64url_encode('访客'.encode())),
                   ('X-Tatai-Connector-Token', connector_token)]
    else:
        if device_id is None:
            raise PermissionError('owner device required')
        headers = [('X-Tatai-Principal', 'remote-device'),
                   ('X-Tatai-Device-Id', b64url_encode(device_id)),
                   ('X-Tatai-Connector-Token', connector_token)]
        sid = None
        if topic.startswith('session:'):
            parts = topic.split(':')
            if len(parts) != 3 or not UUID_RE.fullmatch(parts[1]) or parts[2] not in {'messages', 'meta'}:
                raise PermissionError('invalid session topic')
            sid = parts[1]
        elif topic not in {'board:summary', 'board:sessions', 'board:approvals'}:
            raise PermissionError('owner topic forbidden')

    headers.insert(0, ('Host', paths.HOST))

    def read(target, optional=False):
        response = dispatch_inprocess(server, 'GET', target, headers, b'',
                                      max_response_bytes=32 * 1024 * 1024)
        if response.status != 200:
            if optional and response.status in {403, 404}:
                return None
            raise LookupError(response.status)
        return json.loads(response.body)

    if topic == 'board:summary':
        return read('/api/summary')
    if topic == 'board:sessions':
        result = read('/api/sessions?detail=slim&include_archived=0')
        # Some older HTTP serializers omit the revision on non-fast paths.
        result['sessions_rev'] = result.get('sessions_rev') or sha256(
            json.dumps(result.get('sessions', []), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
        result['rev'] = result['sessions_rev']
        result['board_seq'] = getattr(server, 'event_seq', 0)
        return result
    if topic == 'board:approvals':
        return read('/api/approvals?state=pending')
    if topic == 'share:session':
        return read('/api/share/session')
    if topic.endswith(':messages'):
        return read('/api/sessions/' + sid + '/messages?tail=40&pv=3')
    base = '/api/sessions/' + sid
    followup = read(base + '/followup')
    return {'session_id': sid, 'questions': read(base + '/questions'),
            'followup': followup,
            'confirmation': None if share_scope else read(base + '/confirmation', optional=True),
            'team': (read('/api/share/session').get('session', {}).get('team') if share_scope
                     else read(base + '/team', optional=True))}
