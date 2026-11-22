"""Session allow rules (`allow_session`) and the board-side `auto_edit` judgment.

Both answer the same question: may this request be approved without asking the
user? Both are conservative: whenever the information is incomplete or
ambiguous the answer is "no", and a ticket is opened.

Rule specs are plain dicts (they live on the ticket as ``remember``):

- ``{"type": "command", "tool": T, "command": C, "cwd": D}``: a later request
  with the same tool, the same command text (exact, after trimming outer
  whitespace) and the same working directory (after resolving symlinks).
- ``{"type": "paths", "tool": T, "paths": [P...]}``: a later file change by the
  same tool whose every path (resolved) is one of the remembered paths.
- ``{"type": "edits_in_workspace", "tools": [T...], "roots": [R...]}``: a later
  file change by one of these tools whose every path is inside a root. This is
  what Claude's ``setMode acceptEdits`` suggestion means.

Rules exist only in memory, per board session; nothing here is persisted.
"""
import os
import threading

# Path components the board never auto-approves edits under, even inside the workspace
# (version control and host configuration; Claude's acceptEdits protects the same kind of paths).
PROTECTED_COMPONENTS = frozenset({'.git', '.hg', '.svn', '.claude', '.codex', '.gemini', '.agents', '.antigravity'})
# Claude tools that are plain file edits.
CLAUDE_EDIT_TOOLS = ('Edit', 'Write', 'MultiEdit', 'NotebookEdit')
CLAUDE_COMMAND_TOOLS = ('Bash',)
MAX_RULES_PER_SESSION = 200


# -- paths -----------------------------------------------------------------

def resolve_path(path, base=None):
    """Absolute path with symlinks resolved, or None when it cannot be judged.

    Relative paths are joined to `base` (the request's working directory); with
    no base they cannot be judged. `..` components are resolved by realpath.
    """
    if not isinstance(path, str) or not path.strip() or '\x00' in path:
        return None
    path = os.path.expanduser(path.strip()) if path.strip().startswith('~') else path.strip()
    if not os.path.isabs(path):
        if not isinstance(base, str) or not os.path.isabs(base):
            return None
        path = os.path.join(base, path)
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def is_within(path, root):
    """True when resolved `path` is strictly inside resolved `root` (the root itself is not)."""
    if not path or not root:
        return False
    try:
        return path != root and os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _protected(path, root):
    rel = os.path.relpath(path, root)
    return any(part in PROTECTED_COMPONENTS for part in rel.split(os.sep))


def paths_inside(paths, roots, base=None):
    """True only when there is at least one path and every one resolves strictly inside a root
    and outside the protected components."""
    resolved_roots = [r for r in (resolve_path(x) for x in (roots or ())) if r]
    if not resolved_roots or not paths:
        return False
    for raw in paths:
        resolved = resolve_path(raw, base)
        if resolved is None:
            return False
        root = next((r for r in resolved_roots if is_within(resolved, r)), None)
        if root is None or _protected(resolved, root):
            return False
    return True


def request_paths(request):
    """Every path a file-change request touches (including move targets)."""
    detail = request.get('detail') if isinstance(request.get('detail'), dict) else {}
    out = []
    for item in detail.get('files') or ():
        if isinstance(item, dict):
            for key in ('path', 'move_path'):
                if item.get(key):
                    out.append(item[key])
    for extra in request.get('paths') or ():
        out.append(extra)
    return out


def auto_edit_allows(request, workspace_roots):
    """Board-side `auto_edit` (used for Codex): approve a file change inside the workspace.

    `request` has the ticket shape (``kind``, ``detail.files``, ``detail.cwd``).
    Commands, anything that is not a ``file_change``, changes with no path,
    unresolvable or relative paths without a cwd, paths outside the workspace
    after resolving symlinks and ``..``, and protected paths all go to a human.
    """
    if not isinstance(request, dict) or request.get('kind') != 'file_change':
        return False
    detail = request.get('detail') if isinstance(request.get('detail'), dict) else {}
    paths = request_paths(request)
    return paths_inside(paths, workspace_roots, base=detail.get('cwd') or None)


# -- rule derivation ---------------------------------------------------------

def _command_of(request):
    detail = request.get('detail') if isinstance(request.get('detail'), dict) else {}
    command = detail.get('command')
    return command.strip() if isinstance(command, str) and command.strip() else None


def rule_for_request(request):
    """The rule the board remembers for `allow_session` when the host has no native one
    (Codex `acceptForSession` across turns, Antigravity ACP). [] when none can be derived."""
    if not isinstance(request, dict) or not request.get('tool'):
        return []
    tool = request['tool']
    detail = request.get('detail') if isinstance(request.get('detail'), dict) else {}
    cwd = resolve_path(detail.get('cwd')) if detail.get('cwd') else None
    if request.get('kind') == 'command':
        command = _command_of(request)
        if not command or not cwd:
            return []
        return [{'type': 'command', 'tool': tool, 'command': command, 'cwd': cwd}]
    if request.get('kind') == 'file_change':
        paths = [resolve_path(p, cwd) for p in request_paths(request)]
        if not paths or any(p is None for p in paths):
            return []
        return [{'type': 'paths', 'tool': tool, 'paths': sorted(set(paths))}]
    return []


def rules_from_claude_suggestions(suggestions, *, cwd, roots=()):
    """Translate Claude's `permission_suggestions` into board rules.

    Only two shapes are understood: ``addRules`` (behavior allow) for Bash with
    an exact rule content (wildcards such as ``npm test:*`` are not
    reproduced: no rule, the next one is asked again), and ``setMode
    acceptEdits`` (edits inside the workspace). Everything else yields no rule;
    the CLI process still applies the suggestion for the rest of its own turn.
    """
    out = []
    cwd_real = resolve_path(cwd) if cwd else None
    for suggestion in suggestions or ():
        if not isinstance(suggestion, dict):
            continue
        if suggestion.get('type') == 'addRules' and suggestion.get('behavior') == 'allow':
            for rule in suggestion.get('rules') or ():
                if not isinstance(rule, dict) or rule.get('toolName') not in CLAUDE_COMMAND_TOOLS:
                    continue
                content = rule.get('ruleContent')
                if not isinstance(content, str) or not content.strip() or '*' in content or not cwd_real:
                    continue
                out.append({'type': 'command', 'tool': rule['toolName'], 'command': content.strip(), 'cwd': cwd_real})
        elif suggestion.get('type') == 'setMode' and suggestion.get('mode') == 'acceptEdits':
            real_roots = sorted({r for r in (resolve_path(x) for x in (list(roots) or [cwd])) if r})
            if real_roots:
                out.append({'type': 'edits_in_workspace', 'tools': list(CLAUDE_EDIT_TOOLS), 'roots': real_roots})
    return out


def _valid_rule(rule):
    if not isinstance(rule, dict):
        return False
    kind = rule.get('type')
    if kind == 'command':
        return all(isinstance(rule.get(k), str) and rule.get(k) for k in ('tool', 'command', 'cwd'))
    if kind == 'paths':
        return isinstance(rule.get('tool'), str) and bool(rule.get('tool')) and bool(rule.get('paths'))
    if kind == 'edits_in_workspace':
        return bool(rule.get('tools')) and bool(rule.get('roots'))
    return False


def rule_matches(rule, request):
    """Whether `rule` covers `request` (ticket-shaped dict). Unknown rule types never match."""
    if not _valid_rule(rule) or not isinstance(request, dict):
        return False
    detail = request.get('detail') if isinstance(request.get('detail'), dict) else {}
    tool = request.get('tool')
    kind = rule['type']
    if kind == 'command':
        if request.get('kind') != 'command' or tool != rule['tool']:
            return False
        command = _command_of(request)
        cwd = resolve_path(detail.get('cwd')) if detail.get('cwd') else None
        return command == rule['command'] and cwd is not None and cwd == rule['cwd']
    if request.get('kind') != 'file_change':
        return False
    if kind == 'paths':
        if tool != rule['tool']:
            return False
        cwd = resolve_path(detail.get('cwd')) if detail.get('cwd') else None
        paths = request_paths(request)
        allowed = set(rule['paths'])
        return bool(paths) and all(resolve_path(p, cwd) in allowed for p in paths)
    if kind == 'edits_in_workspace':
        if tool not in rule['tools']:
            return False
        return paths_inside(request_paths(request), rule['roots'], base=detail.get('cwd') or None)
    return False


class SessionRules:
    """In-memory `allow_session` rules per board session. Thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rules = {}

    def add(self, session_id, rules, *, endpoint=None):
        """Remember `rules` for `session_id`; returns how many were added."""
        added = 0
        with self._lock:
            bucket = self._rules.setdefault(session_id, [])
            for rule in rules or ():
                if not _valid_rule(rule):
                    continue
                entry = dict(rule, endpoint=endpoint)
                if entry not in bucket and len(bucket) < MAX_RULES_PER_SESSION:
                    bucket.append(entry)
                    added += 1
        return added

    def match(self, session_id, request):
        """The first rule of `session_id` covering `request`, or None.

        A rule recorded for one endpoint does not apply to another (a session
        does not change endpoint, this is only a safety net).
        """
        with self._lock:
            bucket = list(self._rules.get(session_id) or ())
        endpoint = request.get('endpoint') if isinstance(request, dict) else None
        for rule in bucket:
            if rule.get('endpoint') and endpoint and rule['endpoint'] != endpoint:
                continue
            if rule_matches(rule, request):
                return dict(rule)
        return None

    def list(self, session_id):
        with self._lock:
            return [dict(r) for r in self._rules.get(session_id) or ()]

    def clear(self, session_id=None):
        with self._lock:
            if session_id is None:
                self._rules.clear()
            else:
                self._rules.pop(session_id, None)


__all__ = [
    'PROTECTED_COMPONENTS', 'SessionRules', 'auto_edit_allows', 'is_within', 'paths_inside', 'request_paths',
    'resolve_path', 'rule_for_request', 'rule_matches', 'rules_from_claude_suggestions',
]
