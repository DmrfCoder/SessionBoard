"""Secure in-web file and folder preview resolver for SessionBoard.

Resolves `file://` URIs, workspace-relative paths, bare CLI filenames, and
Antigravity brain artifact paths for an observed session while strictly
enforcing an allowlist of session/workspace roots plus a hard denylist for
credentials, keys, and board secrets.
"""
import os
from pathlib import Path
import re
import stat
from urllib.parse import quote, unquote

UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.IGNORECASE)
FILE_URI_PREFIX_RE = re.compile(r'^file://(?:localhost)?', re.IGNORECASE)
HASH_LINE_RE = re.compile(r'#L(\d+)(?:-L?(\d+))?$', re.IGNORECASE)
COLON_LINE_RE = re.compile(r':(\d+)(?::(\d+)|-(\d+))?$')
NATURAL_SPLIT_RE = re.compile(r'(\d+)')

ANTIGRAVITY_APP_DIRS = ('antigravity', 'antigravity-ide', 'antigravity-cli')
SKIP_WALK_DIRS = frozenset({
    '.git', 'node_modules', '.venv', 'venv', 'build', 'dist',
    'DerivedData', '__pycache__', '.next',
})
SENSITIVE_DIR_PARTS = frozenset({
    '.ssh', '.gnupg', '.aws', '.kube', 'Keychains', 'Cookies',
})
SENSITIVE_DIR_PARTS_LOWER = frozenset({'.ssh', '.gnupg', '.aws', '.kube'})
SENSITIVE_KEY_NAMES = frozenset({'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa'})
SENSITIVE_KEY_PREFIXES = ('id_rsa.', 'id_ed25519.', 'id_ecdsa.', 'id_dsa.')
SENSITIVE_CREDENTIAL_NAMES = frozenset({'.netrc', '.npmrc', '.pypirc', '.git-credentials'})
SENSITIVE_KEY_EXTS = frozenset({'.pem', '.key', '.p12', '.pfx', '.p8', '.jks', '.keystore', '.mobileprovision'})
BOARD_SECRET_FILES = frozenset({
    'token',
    'connector-token',
    'feishu-settings.json',
    'feishu-secret.json',
    'remote-settings.json',
    'auth-settings.json',
    'permissions.json',
    'approvals.json',
    'pinned-sessions.json',
    'confirmation-settings.json',
    'confirmation-pending.json',
})
BOARD_DB_EXTS = ('.sqlite3', '.sqlite3-wal', '.sqlite3-shm', '.db', '.db-wal', '.db-shm')

MARKDOWN_EXTS = frozenset({'.md', '.markdown', '.mdx'})
IMAGE_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
    '.svg': 'image/svg+xml',
    '.bmp': 'image/bmp',
    '.ico': 'image/x-icon',
}
IMAGE_EXTS = frozenset(IMAGE_MIME)
PDF_EXTS = frozenset({'.pdf'})
LANGUAGE_BY_EXT = {
    '.py': 'python', '.pyi': 'python',
    '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
    '.ts': 'typescript', '.mts': 'typescript', '.cts': 'typescript',
    '.tsx': 'tsx', '.jsx': 'jsx',
    '.json': 'json', '.jsonl': 'json',
    '.yaml': 'yaml', '.yml': 'yaml',
    '.toml': 'toml',
    '.csv': 'csv', '.tsv': 'tsv',
    '.log': 'log', '.txt': 'text',
    '.html': 'html', '.htm': 'html', '.xml': 'xml',
    '.css': 'css', '.scss': 'scss', '.less': 'less',
    '.swift': 'swift',
    '.kt': 'kotlin', '.kts': 'kotlin',
    '.java': 'java',
    '.go': 'go',
    '.rs': 'rust',
    '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.cc': 'cpp', '.hpp': 'cpp',
    '.m': 'objc', '.mm': 'objcpp',
    '.sh': 'bash', '.bash': 'bash', '.zsh': 'zsh',
    '.sql': 'sql',
    '.rb': 'ruby', '.php': 'php',
    '.ini': 'ini', '.cfg': 'ini', '.conf': 'conf',
    '.plist': 'xml', '.xcconfig': 'ini', '.pbxproj': 'text',
    '.gitignore': 'text', '.gitattributes': 'text',
}
TEXT_NAMES = frozenset({
    'Makefile', 'Dockerfile', 'Podfile', 'Gemfile', 'Rakefile',
    'LICENSE', 'README', 'CHANGELOG', 'Procfile', 'Justfile',
})

MAX_MARKDOWN_BYTES = 1024 * 1024          # 1 MB
MAX_TEXT_BYTES = 512 * 1024               # 512 KB
MAX_IMAGE_BYTES = 20 * 1024 * 1024        # 20 MB
MAX_PDF_BYTES = 25 * 1024 * 1024          # 25 MB
MAX_RAW_BYTES = 25 * 1024 * 1024          # 25 MB
MAX_DIR_ENTRIES = 200
WALK_MAX_DEPTH = 4
WALK_MAX_ENTRIES = 1500
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def _resolve_safe(path):
    try:
        return Path(path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return Path(path)


def _is_relative_to(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def parse_file_ref(raw_ref, *, home=None):
    """Parse raw path/URI into `(clean_ref, line_start, line_end, is_file_uri)`."""
    if not isinstance(raw_ref, str):
        raise ValueError('无效的文件路径')
    text = raw_ref.strip()
    if not text or '\x00' in text or len(text) > 4096:
        raise ValueError('无效的文件路径')

    line_start = None
    line_end = None
    is_file_uri = bool(FILE_URI_PREFIX_RE.match(text))

    hash_match = HASH_LINE_RE.search(text)
    if hash_match:
        line_start = max(1, int(hash_match.group(1)))
        line_end = max(line_start, int(hash_match.group(2))) if hash_match.group(2) else line_start
        text = text[:hash_match.start()]
    else:
        colon_match = COLON_LINE_RE.search(text)
        if colon_match and colon_match.start() > 0:
            candidate_prefix = text[:colon_match.start()]
            # Avoid mis-stripping a scheme like file:// when nothing follows
            if not candidate_prefix.endswith(':'):
                line_start = max(1, int(colon_match.group(1)))
                if colon_match.group(3):
                    line_end = max(line_start, int(colon_match.group(3)))
                else:
                    line_end = line_start
                text = candidate_prefix

    if is_file_uri:
        text = FILE_URI_PREFIX_RE.sub('', text, count=1)
        text = text.split('#', 1)[0].split('?', 1)[0]
        text = unquote(text)
        if not text.startswith('/'):
            raise ValueError('无效的 file:// 路径')

    if text == '~' or text.startswith('~/'):
        home_path = Path(home) if home else Path.home()
        suffix = text[2:] if text.startswith('~/') else ''
        text = str(home_path / suffix) if suffix else str(home_path)

    if not text or '\x00' in text:
        raise ValueError('无效的文件路径')

    return text, line_start, line_end, is_file_uri


def safe_user_prefixes(*, home=None):
    """Standard safe workspace & temporary prefixes permitted for file previews."""
    home_path = Path(home) if home else Path.home()
    candidates = [
        home_path / 'cdProjects',
        home_path / 'Projects',
        home_path / 'Desktop',
        home_path / 'Documents',
        home_path / 'Downloads',
        Path('/tmp'),
        Path('/private/tmp'),
        Path('/var/folders'),
    ]
    seen = set()
    roots = []
    for item in candidates:
        resolved = _resolve_safe(item)
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _board_data_dirs(*, data_dir=None, home=None):
    """Return board data directories whose secrets must never be exposed by file preview."""
    board_dirs = []
    if data_dir is not None:
        board_dirs.append(Path(data_dir))
    else:
        try:
            from tatai import paths as _tatai_paths
        except ImportError:
            _tatai_paths = None
        if _tatai_paths is not None:
            board_dirs.append(Path(_tatai_paths.DATA_DIR))
    home_path = Path(home) if home else Path.home()
    try:
        from tatai import identity as _tatai_identity
    except ImportError:
        _tatai_identity = None
    parent = _tatai_identity.DATA_DIR_PARENT if _tatai_identity is not None else '.codex'
    name = _tatai_identity.DATA_DIR_NAME if _tatai_identity is not None else 'session-board-ui'
    default_dir = home_path / parent / name
    if default_dir not in board_dirs:
        board_dirs.append(default_dir)
    app_support_dir = home_path / 'Library' / 'Application Support' / 'Tatai'
    if app_support_dir not in board_dirs:
        board_dirs.append(app_support_dir)
    return board_dirs


def _is_hard_denied(resolved, *, data_dir=None, home=None):
    """Return True if `resolved` touches any sensitive directory, credential, key, or board secret."""
    parts = resolved.parts
    for part in parts:
        if part in SENSITIVE_DIR_PARTS or part.lower() in SENSITIVE_DIR_PARTS_LOWER:
            return True
        if part.lower().startswith('.local-credentials'):
            return True

    name = resolved.name
    lower = name.lower()
    if lower.startswith('.env') or lower.startswith('.local-credentials') or lower in SENSITIVE_CREDENTIAL_NAMES:
        return True
    if lower in SENSITIVE_KEY_NAMES or any(lower.startswith(prefix) for prefix in SENSITIVE_KEY_PREFIXES):
        return True
    if resolved.suffix.lower() in SENSITIVE_KEY_EXTS:
        return True

    for bdir in _board_data_dirs(data_dir=data_dir, home=home):
        rbdir = _resolve_safe(bdir)
        if not _is_relative_to(resolved, rbdir):
            continue
        if _is_relative_to(resolved, rbdir / 'uploads') or _is_relative_to(resolved, rbdir / 'chat'):
            continue
        if resolved == rbdir / 'relay' or _is_relative_to(resolved, rbdir / 'relay'):
            return True
        if resolved.parent == rbdir and (
            lower in BOARD_SECRET_FILES
            or lower.startswith('tunnel-ed25519')
            or lower.endswith(BOARD_DB_EXTS)
        ):
            return True
    return False


def is_allowed_preview_path(resolved_path, allowed_roots, *, safe_prefixes=None, data_dir=None, home=None):
    """Verify `resolved_path` is not sensitive AND resides inside `allowed_roots` or `safe_prefixes`."""
    resolved = _resolve_safe(resolved_path)
    if _is_hard_denied(resolved, data_dir=data_dir, home=home):
        return False
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]
    roots = [_resolve_safe(r) for r in (allowed_roots or []) if r is not None]
    return any(_is_relative_to(resolved, root) for root in (*roots, *prefixes))


def session_roots(task, *, child_native_ids=(), gemini_home=None, uploads_dir=None, home=None):
    """Collect session-owned search & allowlist roots `(cwd, brain_dirs, upload_dirs)`."""
    home_path = Path(home) if home else Path.home()
    gemini_base = Path(gemini_home) if gemini_home else (home_path / '.gemini')

    cwd_root = None
    raw_cwd = task.get('cwd') if isinstance(task, dict) else None
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cand = _resolve_safe(raw_cwd)
        if cand.is_dir():
            cwd_root = cand

    brain_dirs = []
    seen_uids = []
    if isinstance(task, dict):
        native_id = task.get('native_session_id')
        if isinstance(native_id, str) and UUID_RE.fullmatch(native_id):
            seen_uids.append(native_id.lower())
    for cid in (child_native_ids or ()):
        if isinstance(cid, str) and UUID_RE.fullmatch(cid) and cid.lower() not in seen_uids:
            seen_uids.append(cid.lower())
    for uid in seen_uids:
        for app_dir in ANTIGRAVITY_APP_DIRS:
            cand = _resolve_safe(gemini_base / app_dir / 'brain' / uid)
            if cand.is_dir() and cand not in brain_dirs:
                brain_dirs.append(cand)

    upload_dirs = []
    if uploads_dir is not None and isinstance(task, dict):
        ubase = _resolve_safe(uploads_dir)
        for key in ('session_id', 'launch_id'):
            val = task.get(key)
            if isinstance(val, str) and UUID_RE.fullmatch(val):
                cand = _resolve_safe(ubase / val)
                if _is_relative_to(cand, ubase) and cand.is_dir() and cand not in upload_dirs:
                    upload_dirs.append(cand)

    allowed = []
    for item in ([cwd_root] if cwd_root else []) + brain_dirs + upload_dirs:
        if item not in allowed:
            allowed.append(item)
    return {
        'cwd': cwd_root,
        'brain_dirs': brain_dirs,
        'upload_dirs': upload_dirs,
        'allowed_roots': allowed,
    }


def _bounded_bare_search(filename, roots, allowed_roots, *, safe_prefixes, data_dir, home):
    """Find the most recently modified exact filename match up to `WALK_MAX_DEPTH`."""
    candidates = [filename]
    if '%' in filename:
        unquoted = unquote(filename)
        if unquoted != filename and '/' not in unquoted:
            candidates.append(unquoted)
    wanted = set(candidates)

    matches = []
    visited = 0
    seen_dirs = set()

    for root in roots:
        if root is None or not root.is_dir():
            continue
        stack = [(root, 0)]
        while stack and visited < WALK_MAX_ENTRIES:
            current_dir, depth = stack.pop()
            rdir = _resolve_safe(current_dir)
            if rdir in seen_dirs:
                continue
            seen_dirs.add(rdir)
            try:
                with os.scandir(rdir) as it:
                    entries = list(it)
            except OSError:
                continue
            for entry in entries:
                visited += 1
                if visited > WALK_MAX_ENTRIES:
                    break
                name = entry.name
                if name in SKIP_WALK_DIRS or name in SENSITIVE_DIR_PARTS or name.lower() in SENSITIVE_DIR_PARTS_LOWER:
                    continue
                if name.lower().startswith('.local-credentials'):
                    continue
                try:
                    is_link = entry.is_symlink()
                    is_dir = (not is_link) and entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if name in wanted:
                    resolved = _resolve_safe(entry.path)
                    if is_allowed_preview_path(resolved, allowed_roots, safe_prefixes=safe_prefixes, data_dir=data_dir, home=home):
                        try:
                            mtime = resolved.stat().st_mtime
                        except OSError:
                            mtime = 0.0
                        matches.append((mtime, resolved))
                if is_dir and depth < WALK_MAX_DEPTH:
                    stack.append((Path(entry.path), depth + 1))

    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1]


def resolve_preview_path(
    raw_ref,
    task,
    *,
    base=None,
    child_native_ids=(),
    gemini_home=None,
    uploads_dir=None,
    data_dir=None,
    home=None,
    safe_prefixes=None,
):
    """Resolve `raw_ref` for `task` and enforce security checks.

    Returns `(resolved_path, line_start, line_end)`.
    Raises `ValueError` (400), `PermissionError` (403), or `FileNotFoundError` (404).
    """
    clean_ref, line_start, line_end, _ = parse_file_ref(raw_ref, home=home)
    roots_info = session_roots(
        task,
        child_native_ids=child_native_ids,
        gemini_home=gemini_home,
        uploads_dir=uploads_dir,
        home=home,
    )
    allowed_roots = roots_info['allowed_roots']
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]

    base_dir = None
    if isinstance(base, str) and base.strip():
        clean_base, _, _, _ = parse_file_ref(base, home=home)
        resolved_base = _resolve_safe(clean_base)
        if not is_allowed_preview_path(resolved_base, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
            raise PermissionError('不允许预览此目录')
        if resolved_base.is_dir():
            base_dir = resolved_base

    # Case 1: Absolute path
    if os.path.isabs(clean_ref):
        resolved = _resolve_safe(clean_ref)
        if not is_allowed_preview_path(resolved, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
            raise PermissionError('不允许预览此路径')
        if not resolved.exists() and '%' in clean_ref:
            unquoted_abs = unquote(clean_ref)
            if '\x00' in unquoted_abs:
                raise ValueError('无效的文件路径')
            alt = _resolve_safe(unquoted_abs)
            if not is_allowed_preview_path(alt, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
                raise PermissionError('不允许预览此路径')
            if alt.exists():
                resolved = alt
        if not resolved.exists():
            raise FileNotFoundError('文件或目录不存在')
        return resolved, line_start, line_end

    # Case 2: Relative path
    search_roots = []
    for item in ([base_dir] if base_dir else []) + allowed_roots:
        if item is not None and item not in search_roots:
            search_roots.append(item)

    if not search_roots:
        # Even without search roots, check if clean_ref (or unquoted form) is obviously a sensitive path/traversal
        for variant in (clean_ref, unquote(clean_ref) if '%' in clean_ref else clean_ref):
            if '\x00' in variant or os.path.isabs(variant):
                raise PermissionError('不允许预览此路径')
            probe = _resolve_safe(variant)
            if _is_hard_denied(probe, data_dir=data_dir, home=home) or '..' in Path(variant.replace('\\', '/')).parts:
                raise PermissionError('不允许预览此路径')
        raise FileNotFoundError('当前会话没有可解析的工作目录')

    denied = False

    rel_variants = [clean_ref]
    if '%' in clean_ref:
        unquoted_rel = unquote(clean_ref)
        if unquoted_rel != clean_ref:
            rel_variants.append(unquoted_rel)

    for rel in rel_variants:
        if '\x00' in rel or os.path.isabs(rel) or rel.startswith('\\'):
            denied = True
            continue
        rel_has_parent = '..' in Path(rel.replace('\\', '/')).parts
        for root in search_roots:
            cand = _resolve_safe(root / rel)
            if _is_hard_denied(cand, data_dir=data_dir, home=home):
                denied = True
                continue
            if rel_has_parent:
                # Relative `..` may stay inside the root, inside session-owned allowed_roots,
                # or within the same safe prefix that `base_dir` came from.
                same_base_prefix = (
                    base_dir is not None
                    and any(_is_relative_to(base_dir, p) and _is_relative_to(cand, p) for p in prefixes)
                )
                in_session_bounds = _is_relative_to(cand, root) or any(_is_relative_to(cand, ar) for ar in allowed_roots)
                if not (in_session_bounds or same_base_prefix):
                    denied = True
                    continue
            if not is_allowed_preview_path(cand, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
                denied = True
                continue
            if cand.exists():
                return cand, line_start, line_end

    if denied:
        raise PermissionError('不允许预览此路径')

    # Case 3: Bare filename bounded search (e.g. `m1-ui-verification.md`, `01-cover.png`)
    if '/' not in clean_ref and '\\' not in clean_ref and clean_ref not in {'.', '..'}:
        # Deny bare sensitive filenames immediately even before walking
        if _is_hard_denied(search_roots[0] / clean_ref, data_dir=data_dir, home=home):
            raise PermissionError('不允许预览此路径')
        walk_roots = [r for r in ([base_dir, roots_info['cwd']] + roots_info['brain_dirs']) if r is not None]
        found = _bounded_bare_search(
            clean_ref,
            walk_roots,
            allowed_roots,
            safe_prefixes=prefixes,
            data_dir=data_dir,
            home=home,
        )
        if found is not None:
            return found, line_start, line_end

    raise FileNotFoundError('文件或目录不存在')


def _natural_key(name):
    return [int(part) if part.isdigit() else part.lower() for part in NATURAL_SPLIT_RE.split(name)]


def _raw_url(session_id, path_obj, *, download=False):
    url = f'/api/sessions/{session_id}/file-raw?path={quote(str(path_obj), safe="")}'
    return url + '&download=1' if download else url


def _read_regular_bounded(resolved, max_bytes):
    """Open `resolved` non-blockingly, verify it is a regular file, and read up to `max_bytes + 1` bytes.

    Prevents blocking DoS on FIFOs / device nodes and TOCTOU size bypasses.
    """
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(resolved), flags)
    except (FileNotFoundError, IsADirectoryError):
        raise
    except OSError as exc:
        raise PermissionError('仅支持预览常规文件') from exc
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError('不能直接读取目录原始字节')
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError('仅支持预览常规文件')
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            piece = os.read(fd, min(65536, remaining))
            if not piece:
                break
            chunks.append(piece)
            remaining -= len(piece)
        return st, b''.join(chunks)
    finally:
        os.close(fd)


def build_preview_payload(
    resolved_path,
    session_id,
    *,
    line_start=None,
    line_end=None,
    allowed_roots=(),
    safe_prefixes=None,
    data_dir=None,
    home=None,
):
    """Build the JSON preview payload for an already-authorized `resolved_path`."""
    resolved = _resolve_safe(resolved_path)
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]

    st = resolved.stat()
    if stat.S_ISDIR(st.st_mode):
        raw_entries = []
        try:
            with os.scandir(resolved) as it:
                for entry in it:
                    if entry.name.startswith('.'):
                        continue
                    entry_resolved = _resolve_safe(entry.path)
                    if not is_allowed_preview_path(
                        entry_resolved,
                        allowed_roots,
                        safe_prefixes=prefixes,
                        data_dir=data_dir,
                        home=home,
                    ):
                        continue
                    try:
                        entry_st = entry_resolved.stat()
                    except OSError:
                        continue
                    is_dir = stat.S_ISDIR(entry_st.st_mode)
                    if not is_dir and not stat.S_ISREG(entry_st.st_mode):
                        continue
                    ext = entry_resolved.suffix.lower()
                    is_image = (not is_dir) and (ext in IMAGE_EXTS)
                    raw_entries.append({
                        'name': entry.name,
                        'path': str(entry_resolved),
                        'is_dir': is_dir,
                        'size': 0 if is_dir else entry_st.st_size,
                        'mtime': entry_st.st_mtime,
                        'is_image': is_image,
                        'raw_url': _raw_url(session_id, entry_resolved) if is_image else None,
                    })
        except OSError as exc:
            raise PermissionError('无法读取目录内容') from exc
        raw_entries.sort(key=lambda item: (0 if item['is_dir'] else 1, _natural_key(item['name'])))
        total = len(raw_entries)
        return {
            'kind': 'directory',
            'name': resolved.name or str(resolved),
            'path': str(resolved),
            'dir': str(resolved),
            'entries': raw_entries[:MAX_DIR_ENTRIES],
            'total': total,
            'truncated': total > MAX_DIR_ENTRIES,
        }

    if not stat.S_ISREG(st.st_mode):
        raise PermissionError('仅支持预览常规文件')

    size = st.st_size
    ext = resolved.suffix.lower()
    raw_url = _raw_url(session_id, resolved)
    download_url = _raw_url(session_id, resolved, download=True)

    if ext in MARKDOWN_EXTS:
        st, chunk = _read_regular_bounded(resolved, MAX_MARKDOWN_BYTES)
        size = st.st_size
        truncated = len(chunk) > MAX_MARKDOWN_BYTES
        text = chunk[:MAX_MARKDOWN_BYTES].decode('utf-8', errors='replace')
        payload = {
            'kind': 'markdown',
            'name': resolved.name,
            'path': str(resolved),
            'dir': str(resolved.parent),
            'size': size,
            'content': text,
            'truncated': truncated,
            'download_url': download_url,
        }
        if line_start is not None:
            payload['line_start'] = line_start
            payload['line_end'] = line_end or line_start
        return payload

    if ext in IMAGE_EXTS and size <= MAX_IMAGE_BYTES:
        return {
            'kind': 'image',
            'name': resolved.name,
            'path': str(resolved),
            'dir': str(resolved.parent),
            'size': size,
            'raw_url': raw_url,
            'download_url': download_url,
        }

    if ext in PDF_EXTS and size <= MAX_PDF_BYTES:
        return {
            'kind': 'pdf',
            'name': resolved.name,
            'path': str(resolved),
            'dir': str(resolved.parent),
            'size': size,
            'raw_url': raw_url,
            'download_url': download_url,
        }

    # Text/code detection: known text extension/name OR no NUL byte in first 8 KB
    is_known_text = ext in LANGUAGE_BY_EXT or resolved.name in TEXT_NAMES
    st, chunk = _read_regular_bounded(resolved, MAX_TEXT_BYTES)
    size = st.st_size
    head = chunk[:8192]
    has_nul = b'\x00' in head
    if not has_nul and (is_known_text or (ext not in IMAGE_EXTS and ext not in PDF_EXTS)):
        truncated = len(chunk) > MAX_TEXT_BYTES
        text = chunk[:MAX_TEXT_BYTES].decode('utf-8', errors='replace')
        total_lines = len(text.splitlines()) if text else 0
        return {
            'kind': 'text',
            'name': resolved.name,
            'path': str(resolved),
            'dir': str(resolved.parent),
            'size': size,
            'language': LANGUAGE_BY_EXT.get(ext, 'text'),
            'content': text,
            'total_lines': total_lines,
            'line_start': line_start,
            'line_end': line_end,
            'truncated': truncated,
            'download_url': download_url,
        }

    return {
        'kind': 'binary',
        'name': resolved.name,
        'path': str(resolved),
        'dir': str(resolved.parent),
        'size': size,
        'download_url': download_url,
    }


def _attachment_header(filename):
    ascii_fallback = re.sub(r'[^A-Za-z0-9._-]', '_', filename) or 'download'
    utf8_name = quote(filename, safe='')
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_name}'


def read_raw_file(resolved_path, *, download=False):
    """Read raw bytes and safe response headers for `GET /api/sessions/<sid>/file-raw`.

    Returns `(data_bytes, content_type, extra_headers)`.
    Raises `IsADirectoryError` (400), `PermissionError` (403), or `OverflowError` (413).
    """
    resolved = _resolve_safe(resolved_path)
    st = resolved.stat()
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError('不能直接读取目录原始字节')
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError('仅支持预览常规文件')
    if st.st_size > MAX_RAW_BYTES:
        raise OverflowError('文件过大，超过 25 MB 预览限制')
    _, data = _read_regular_bounded(resolved, MAX_RAW_BYTES)
    if len(data) > MAX_RAW_BYTES:
        raise OverflowError('文件过大，超过 25 MB 预览限制')
    ext = resolved.suffix.lower()
    extra_headers = {}

    if download:
        content_type = IMAGE_MIME.get(ext) or ('application/pdf' if ext in PDF_EXTS else 'application/octet-stream')
        extra_headers['Content-Disposition'] = _attachment_header(resolved.name)
        if ext == '.svg':
            extra_headers['Content-Security-Policy'] = SVG_CSP
        elif ext not in IMAGE_MIME and ext not in PDF_EXTS:
            extra_headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
        return data, content_type, extra_headers

    if ext in IMAGE_MIME:
        content_type = IMAGE_MIME[ext]
        if ext == '.svg':
            extra_headers['Content-Security-Policy'] = SVG_CSP
        return data, content_type, extra_headers

    if ext in PDF_EXTS:
        return data, 'application/pdf', extra_headers

    # Never serve arbitrary HTML/JS inline on the board origin
    extra_headers['Content-Disposition'] = _attachment_header(resolved.name)
    extra_headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return data, 'application/octet-stream', extra_headers
