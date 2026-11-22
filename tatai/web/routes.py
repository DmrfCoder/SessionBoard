"""The board's HTTP paths: the patterns of the per-session and per-launch endpoints."""
import re

CLAUDE_LAUNCH_PATH_RE = re.compile('^/api/claude-launch/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$')
ANTIGRAVITY_LAUNCH_PATH_RE = re.compile('^/api/antigravity-launch/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$')
MESSAGE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/messages$')
IMAGE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/images/(\\d+)/(\\d+)$')
UPLOAD_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/uploads$')
DRAFT_UPLOAD_PATH_RE = re.compile('^/api/drafts/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/uploads$')
FOLLOWUP_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/followup$')
APPROVAL_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/approval$')
QUESTIONS_PATH_RE = re.compile('^/api/sessions/([0-9a-f-]{36})/questions$')
READ_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/read$')
ARCHIVE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/archive$')
INTERRUPT_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/interrupt$')
CONFIRMATION_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/confirmation$')
CONFIRMATION_RESOLVE_PATH_RE = re.compile('^/api/sessions/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/confirmation/resolve$')
