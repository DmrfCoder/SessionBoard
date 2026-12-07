"""Load optional browser skins from the board's local data directory."""
from contextlib import ExitStack
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import stat

from tatai import paths


SKIN_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,39}$')
_NAME = SKIN_NAME_RE.pattern[1:-1]
SKIN_PAGE_RE = re.compile(rf'^/skin/({_NAME})$')
SKIN_TASK_PAGE_RE = re.compile(rf'^/skin/({_NAME})/tasks/([0-9a-f-]{{36}})$')
LOCAL_SKIN_ASSET_RE = re.compile(rf'^/local-skins/({_NAME})/(skin\.(?:css|js))$')

SKINS_DIR = 'local-skins'
CONFIG_FILE = 'local-ui.json'
ASSET_TYPES = {
    'skin.css': 'text/css; charset=utf-8',
    'skin.js': 'text/javascript; charset=utf-8',
}
MAX_CONFIG_BYTES = 16 * 1024
MAX_ASSET_BYTES = 512 * 1024


def valid_skin_name(name):
    return isinstance(name, str) and SKIN_NAME_RE.fullmatch(name) is not None


def _reject_json_constant(value):
    raise ValueError(f'Invalid JSON constant: {value}')


def read_utf8_file(base, parts, limit, *, mode=None):
    """Read a UTF-8 file at trusted relative path components, or return None."""
    try:
        root = Path(base).resolve(strict=True)
        candidate = root.joinpath(*parts)
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or resolved != candidate:
            return None

        # Resolve checks the boundary. Open every component relative to its
        # parent descriptor so a later symlink swap cannot bypass that check.
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = os.open(root, directory_flags)
            stack.callback(os.close, parent)
            for component in parts[:-1]:
                parent = os.open(component, directory_flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit:
                return None
            if mode is not None and stat.S_IMODE(info.st_mode) != mode:
                return None
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                body = stream.read(limit + 1)
        if len(body) <= limit:
            body.decode('utf-8')
            return body
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def load_local_ui_config(data_dir=None):
    base = paths.DATA_DIR if data_dir is None else data_dir
    raw = read_utf8_file(base, (CONFIG_FILE,), MAX_CONFIG_BYTES, mode=0o600)
    if raw is None:
        return {}
    try:
        config = json.loads(raw.decode('utf-8'), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return {}
    return config if isinstance(config, dict) else {}


def read_skin_asset(name, filename, data_dir=None):
    if not valid_skin_name(name) or not isinstance(filename, str) or filename not in ASSET_TYPES:
        return None
    base = paths.DATA_DIR if data_dir is None else data_dir
    body = read_utf8_file(base, (SKINS_DIR, name, filename), MAX_ASSET_BYTES)
    return (body, ASSET_TYPES[filename]) if body is not None else None


def skin_exists(name, data_dir=None):
    return any(read_skin_asset(name, filename, data_dir) is not None for filename in ASSET_TYPES)


def render_skinned_page(page_html, skin_name, *, route_path=None, data_dir=None):
    assets = {}
    for filename in ASSET_TYPES:
        asset = read_skin_asset(skin_name, filename, data_dir)
        if asset is not None:
            version = sha256(asset[0]).hexdigest()[:12]
            assets[filename] = f'/local-skins/{skin_name}/{filename}?v={version}'
    if not assets:
        return None

    tags = [f'<meta name="tower-local-skin" content="{skin_name}">']
    if route_path is not None:
        tags.append(f'<meta name="tower-local-skin-route" content="{escape(route_path)}">')
    if 'skin.css' in assets:
        tags.append(f'<link rel="stylesheet" href="{assets["skin.css"]}">')
    if 'skin.js' in assets:
        tags.append(f'<script src="{assets["skin.js"]}"></script>')
    return page_html.replace('</head>', '\n'.join(tags) + '\n</head>', 1)


def root_skin_name(data_dir=None):
    config = load_local_ui_config(data_dir)
    name = config.get('default_skin')
    if config.get('apply_on_root') is True and skin_exists(name, data_dir):
        return name
    return None


def default_open_path(data_dir=None):
    config = load_local_ui_config(data_dir)
    name = config.get('default_skin')
    if config.get('default_open_skin_url', True) is True and skin_exists(name, data_dir):
        return f'/skin/{name}'
    return None
