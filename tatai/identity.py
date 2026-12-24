"""Product identity: every name, label, port and environment variable the board is known by.

decisions.md D2: these live here and nowhere else. During v1.0 development
they keep the old SessionBoard values, because the owner's daily installation
uses them; M4-7 switches them in one rehearsed step, together with migrating
the data directory.

Read them as module attributes at the point of use (``identity.SERVICE``),
never ``from tatai.identity import ...``, so one change (or one test patch)
reaches every reader. Runtime locations derived from these values (the data
directory, the listening port) are in tatai/paths.py.

Some modules in scripts/ still spell these values out themselves; they switch
to this module as the backend split moves them into tatai/ (see
docs/design/backend-split-plan.md, appendix B).
"""

# Names people see.
BUNDLE_NAME = 'SessionBoard'  # ASCII .app bundle and executable name (SessionBoard -> Tatai)
PRODUCT_NAME = 'SessionBoard'
PAGE_TITLE = 'AI SessionBoard'  # assets/dashboard.html <title>
ANTIGRAVITY_SIDECAR_TITLE = 'SessionBoard App Bridge'  # display_name of the Antigravity sidecar

# The resident service: SERVICE is the `service` field of /health (service_control.SERVICE).
SERVICE = 'session-board'
LAUNCHD_LABEL = 'com.codex.session-board-ui'  # service_control.LABEL
TUNNEL_LAUNCHD_LABEL = 'com.codex.session-board-tunnel'  # tunnel_control.LABEL
DEFAULT_PORT = 50544
GATEWAY_PORT = 50543  # remote_gateway.py default listening port
TUNNEL_PORT = 50542  # remote_gateway.py default upstream (tunnel) port

# Default data directory: ~/<DATA_DIR_PARENT>/<DATA_DIR_NAME>.
DATA_DIR_PARENT = '.codex'
DATA_DIR_NAME = 'session-board-ui'  # trae_integration.DATA_NAME

# Environment variables.
ENV_DATA_DIR = 'BOARD_DATA_DIR'
ENV_PORT = 'BOARD_PORT'
ENV_OBSERVED_SINCE = 'BOARD_OBSERVED_SINCE'
ENV_STATUSLINE_DATA_DIR = 'SESSION_BOARD_DATA_DIR'  # read by the copied statusline scripts
ENV_CLI_RUNNER = 'SESSION_BOARD_CLI_RUNNER'
ENV_CLI_PROVIDER = 'SESSION_BOARD_CLI_PROVIDER'
ENV_ROOT_SESSION = 'SESSION_BOARD_ROOT_SESSION'
ENV_DISPATCH_SCRIPT = 'TOWER_DISPATCH_SCRIPT'
ENV_SOURCE_SESSION = 'TOWER_SESSION_ID'
ENV_TEAM_ROOT_SESSION = 'TOWER_TEAM_ROOT_SESSION'
ENV_TEAM_ROLE_ID = 'TOWER_TEAM_ROLE_ID'
ENV_TEAM_ROLE_MENTION = 'TOWER_TEAM_ROLE_MENTION'
ENV_AGY_LAUNCH_ID = 'SESSION_BOARD_AGY_LAUNCH_ID'
RUNNER_IDENTITY_ENV_KEYS = frozenset(
    f'{prefix}_{suffix}'
    for prefix in ('SESSION_BOARD', 'TATAI', 'TOWER')
    for suffix in ('CLI_RUNNER', 'CLI_PROVIDER', 'ROOT_SESSION', 'AGY_LAUNCH_ID',
                   'SESSION_ID', 'TEAM_ROOT_SESSION', 'TEAM_ROLE_ID', 'TEAM_ROLE_MENTION', 'DISPATCH_SCRIPT')
)
ENV_GATEWAY_HOST = 'BOARD_GATEWAY_HOST'
ENV_GATEWAY_PORT = 'BOARD_GATEWAY_PORT'
ENV_TUNNEL_PORT = 'BOARD_TUNNEL_PORT'
ENV_LOCAL_ORIGIN = 'BOARD_LOCAL_ORIGIN'
ENV_PUBLIC_ORIGINS = 'BOARD_PUBLIC_ORIGINS'
ENV_BASE_PATH = 'BOARD_BASE_PATH'
ENV_TOKEN_HASH_FILE = 'BOARD_TOKEN_HASH_FILE'
ENV_AUTH_ENFORCE = 'BOARD_AUTH_ENFORCE'

# Local authentication cookie name (D8; renamed together with other identifiers in M4-7).
COOKIE_SESSION = 'session_board_auth'

# Host plugins and their marketplaces.
CODEX_PLUGIN = 'session-board'  # project_install.PLUGIN_NAMES
CODEX_MARKETPLACE = 'personal'  # plugin id 'session-board@personal'
CLAUDE_PLUGIN = 'session-board-claude'  # claude_integration.PLUGIN
CLAUDE_MARKETPLACE = 'session-board-local'  # claude_integration.MARKETPLACE
ANTIGRAVITY_PLUGIN = 'session-board-antigravity'  # antigravity_integration.PLUGIN
ANTIGRAVITY_SIDECAR = 'app_bridge'  # antigravity_integration.SIDECAR_NAME
ANTIGRAVITY_SIDECAR_ID = 'session-board-antigravity/app_bridge'  # key in ~/.gemini/config/config.json
TRAE_SOCKET_PREFIX = 'session-board-trae-'  # trae_integration.SOCKET_PREFIX

# Bundle identifier of the temporary bundle used to render the Antigravity logo.
LOGO_BUNDLE_ID = 'session-board.antigravity.logo'


# Host launchers construct their runners synchronously. Context-local defaults let
# team resumes carry provenance without changing the public single-host APIs.
from contextlib import contextmanager
from contextvars import ContextVar

_runner_dispatch_identity = ContextVar('runner_dispatch_identity', default={})


def runner_dispatch_identity():
    return dict(_runner_dispatch_identity.get())


@contextmanager
def team_runner_identity(*, team_root_session_id, team_role_id, team_role_mention):
    token = _runner_dispatch_identity.set(dict(
        team_root_session_id=team_root_session_id, team_role_id=team_role_id,
        team_role_mention=team_role_mention,
    ))
    try:
        yield
    finally:
        _runner_dispatch_identity.reset(token)
