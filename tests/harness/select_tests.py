#!/usr/bin/env python3
"""Select and run only the Python and frontend tests affected by changed files.

    python3 tests/harness/select_tests.py [--list] [--json] [--base REF] [file1 file2 ...]

Static, stdlib-only analysis: builds a reference index from Python test ASTs
and frontend test import/require/readFileSync/legacy() patterns without ever
importing product modules. Execution always delegates to tests/harness/isolate.py
so sandbox isolation and guard checks are preserved.
"""
import argparse
import ast
from collections import defaultdict, deque
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys

REPO = Path(__file__).resolve().parents[2]

SKIP_DIR_PARTS = frozenset({
    '.git', '.venv', 'node_modules', '__pycache__', 'dist', 'build', 'macos',
})
IGNORED_ARTIFACT_PREFIXES = ('dist/', 'build/', 'macos/')
IGNORED_ARTIFACT_PATHS = frozenset({'assets/dashboard.html'})

_DOTTED_MOD_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$')
_MODULE_FILE_EXTS = ('.py', '.cjs', '.mjs', '.js', '.css', '.sh', '.swift', '.html', '.json')
_FRONTEND_EXTS = ('.js', '.cjs', '.mjs', '.css', '.html', '.json')
_JS_COMMENT_RE = re.compile(r'(?:^|\s)//[^\n]*|/\*[\s\S]*?\*/', re.M)
_JS_LEGACY_CALL_RE = re.compile(r'\blegacy\s*\(([^)]*)\)', re.S)
_JS_IMPORT_WEB_MOD_RE = re.compile(r'\bimportWebModule\s*\(\s*[\'"]([^\'"]+)[\'"]\s*\)')
_JS_REQUIRE_RE = re.compile(r'\brequire\s*\(\s*[\'"]([^\'"]+)[\'"]\s*\)')
_JS_FROM_RE = re.compile(r'\b(?:import|export)\b[^;\n]*?\bfrom\s*[\'"]([^\'"]+)[\'"]')
_JS_SIDE_EFFECT_IMPORT_RE = re.compile(r'^\s*import\s+[\'"]([^\'"]+)[\'"]', re.M)
_JS_DYNAMIC_IMPORT_RE = re.compile(r'\bimport\s*\(\s*[\'"]([^\'"]+)[\'"]\s*\)')
_JS_URL_RE = re.compile(r'\bnew\s+URL\s*\(\s*[\'"]([^\'"]+)[\'"]\s*,\s*import\.meta\.url\s*\)')
_JS_PATH_JOIN_RE = re.compile(r'\bpath\.join\s*\(([^)]+)\)')
_JS_STRING_LIT_RE = re.compile(r'[\'"]([^\'"\n]+)[\'"]')


def normalize_repo_path(raw_path, repo=REPO):
    """Normalize an explicit or git-reported path to a clean repo-relative POSIX path."""
    text = str(raw_path or '').strip().replace('\\', '/')
    if not text:
        return ''
    repo_resolved = os.path.realpath(repo)
    candidate = Path(text)
    if candidate.is_absolute():
        resolved = os.path.realpath(text)
        try:
            rel = os.path.relpath(resolved, repo_resolved).replace('\\', '/')
        except ValueError:
            return posixpath.normpath(text)
        text = rel
    norm = posixpath.normpath(text.lstrip('./'))
    return '' if norm in ('', '.') else norm


def is_ignored_artifact(rel_path):
    """Return True for pure docs or generated artifacts excluded from stem/transitive matching."""
    return (
        rel_path.endswith('.md')
        or rel_path in IGNORED_ARTIFACT_PATHS
        or rel_path.startswith(IGNORED_ARTIFACT_PREFIXES)
    )


def _git_lines(repo, *args, check=True):
    proc = subprocess.run(
        ['git', '-c', 'core.quotepath=false', *args],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        if check:
            detail = (proc.stderr or proc.stdout or '').strip()
            raise RuntimeError(f'git {" ".join(args)} failed: {detail}')
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def discover_changed_files(repo=REPO, base=None):
    """Collect changed and untracked repo-relative file paths from git."""
    paths = []
    if base:
        paths.extend(_git_lines(repo, 'diff', '--name-only', f'{base}...HEAD', check=True))
    has_head = subprocess.run(
        ['git', 'rev-parse', '--verify', 'HEAD'],
        cwd=repo,
        capture_output=True,
    ).returncode == 0
    if has_head:
        paths.extend(_git_lines(repo, 'diff', '--name-only', 'HEAD', check=False))
        paths.extend(_git_lines(repo, 'diff', '--cached', '--name-only', check=False))
    else:
        # Unborn HEAD (brand-new repo with no commits yet).
        paths.extend(_git_lines(repo, 'diff', '--name-only', check=False))
        paths.extend(_git_lines(repo, 'diff', '--cached', '--name-only', '--root', check=False))
    paths.extend(_git_lines(repo, 'ls-files', '--others', '--exclude-standard', check=False))
    normalized = {normalize_repo_path(p, repo=repo) for p in paths}
    return sorted(p for p in normalized if p)


def _docstring_nodes(tree):
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docs.add(node.body[0].value)
    return docs


def _index_python_test(test_path, repo):
    rel_test = test_path.relative_to(repo).as_posix()
    source = test_path.read_text(encoding='utf-8', errors='replace')
    tree = ast.parse(source, filename=str(test_path))
    docs = _docstring_nodes(tree)

    modules = set()
    string_modules = set()
    exact_paths = set()
    basenames = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
                for alias in node.names:
                    if alias.name != '*':
                        modules.add(f'{node.module}.{alias.name}')
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docs:
            s = node.value.strip()
            if not s or '\n' in s or ' ' in s:
                continue
            norm = s.replace('\\', '/').lstrip('./')
            if norm.endswith('.md'):
                continue
            if norm.endswith(_MODULE_FILE_EXTS):
                if '/' in norm and not norm.startswith('/'):
                    exact_paths.add(posixpath.normpath(norm))
                    if norm.endswith('.py'):
                        basenames.add(posixpath.basename(norm))
                elif '/' not in norm and norm.endswith('.py'):
                    basenames.add(norm)
            elif _DOTTED_MOD_RE.fullmatch(s):
                parts = s.split('.')
                for i in range(2, len(parts) + 1):
                    string_modules.add('.'.join(parts[:i]))

    return {
        'path': rel_test,
        'modules': modules,
        'string_modules': string_modules,
        'exact_paths': exact_paths,
        'basenames': basenames,
    }


def _resolve_rel_posix(base_dir_posix, spec):
    joined = posixpath.join(base_dir_posix, spec) if base_dir_posix else spec
    norm = posixpath.normpath(joined)
    if norm.startswith('../') or norm == '..':
        return ''
    return norm


def _index_js_test(test_path, repo):
    rel_test = test_path.relative_to(repo).as_posix()
    base_dir = posixpath.dirname(rel_test)
    raw = test_path.read_text(encoding='utf-8', errors='replace')
    src = _JS_COMMENT_RE.sub('', raw)

    exact_paths = set()
    basenames = set()
    legacy_names = set()

    for match in _JS_LEGACY_CALL_RE.finditer(src):
        for name in _JS_STRING_LIT_RE.findall(match.group(1)):
            clean = name.strip().lstrip('./')
            if clean:
                legacy_names.add(clean)
                exact_paths.add(f'web/src/legacy/{clean}')
                basenames.add(posixpath.basename(clean))

    for match in _JS_IMPORT_WEB_MOD_RE.finditer(src):
        clean = match.group(1).strip().lstrip('/')
        if clean:
            exact_paths.add(posixpath.normpath(f'web/src/{clean}'))

    for regex in (_JS_REQUIRE_RE, _JS_FROM_RE, _JS_SIDE_EFFECT_IMPORT_RE, _JS_DYNAMIC_IMPORT_RE, _JS_URL_RE):
        for match in regex.finditer(src):
            spec = match.group(1).strip()
            if spec.startswith(('./', '../')):
                resolved = _resolve_rel_posix(base_dir, spec)
                if resolved:
                    exact_paths.add(resolved)
                    basenames.add(posixpath.basename(resolved))

    for match in _JS_PATH_JOIN_RE.finditer(src):
        parts = [p.strip().strip('/') for p in _JS_STRING_LIT_RE.findall(match.group(1)) if p.strip()]
        if parts and parts[0] in ('web', 'scripts', 'tests', 'assets', 'plugins'):
            joined = posixpath.normpath('/'.join(parts))
            exact_paths.add(joined)
            basenames.add(posixpath.basename(joined))

    for lit in _JS_STRING_LIT_RE.findall(src):
        s = lit.strip().replace('\\', '/').lstrip('./')
        if not s or ' ' in s or s.endswith('.md'):
            continue
        if s.startswith(('web/', 'scripts/', 'tests/', 'plugins/', 'assets/dashboard.html')):
            exact_paths.add(posixpath.normpath(s))
        elif '/' not in s and s.endswith(('.js', '.cjs', '.mjs', '.css')):
            basenames.add(s)

    return {
        'path': rel_test,
        'exact_paths': exact_paths,
        'basenames': basenames,
        'legacy_names': legacy_names,
    }


def _collect_unique_basenames(repo):
    py_counts = defaultdict(int)
    js_counts = defaultdict(int)
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in SKIP_DIR_PARTS]
        rel_root = Path(root).relative_to(repo).as_posix()
        for fname in files:
            rel_file = fname if rel_root == '.' else f'{rel_root}/{fname}'
            if is_ignored_artifact(rel_file):
                continue
            if fname.endswith('.py'):
                py_counts[fname] += 1
            elif fname.endswith(('.js', '.cjs', '.mjs', '.css')) and rel_file.startswith(('web/', 'scripts/', 'plugins/')):
                js_counts[fname] += 1
    return (
        {name for name, count in py_counts.items() if count == 1},
        {name for name, count in js_counts.items() if count == 1},
    )


def _build_web_reverse_graph(repo):
    """Build reverse import graph (target -> set of importers) for web/ ES modules and tools."""
    reverse = defaultdict(set)
    web_dir = repo / 'web'
    if not web_dir.is_dir():
        return reverse
    for path in web_dir.rglob('*'):
        if not path.is_file() or path.suffix not in ('.js', '.mjs', '.cjs'):
            continue
        if any(part in SKIP_DIR_PARTS for part in path.parts):
            continue
        rel = path.relative_to(repo).as_posix()
        # Do not fan out through top-level bundle entry points; they bundle the whole app.
        if rel in ('web/src/bridge.js', 'web/src/shell.js'):
            continue
        base_dir = posixpath.dirname(rel)
        raw = path.read_text(encoding='utf-8', errors='replace')
        src = _JS_COMMENT_RE.sub('', raw)
        for regex in (_JS_FROM_RE, _JS_REQUIRE_RE, _JS_DYNAMIC_IMPORT_RE):
            for match in regex.finditer(src):
                spec = match.group(1).strip()
                if spec.startswith(('./', '../')):
                    target = _resolve_rel_posix(base_dir, spec)
                    if target:
                        reverse[target].add(rel)
    if (repo / 'web' / 'tools' / 'assemble.cjs').is_file():
        reverse['web/src/index.html'].add('web/tools/assemble.cjs')
        reverse['web/src/manifest.json'].add('web/tools/assemble.cjs')
    return reverse


def build_test_index(repo=REPO):
    """Scan tests/test_*.py, tests/test_*.cjs, and tests/test_*.mjs statically."""
    tests_dir = repo / 'tests'
    py_tests = []
    js_tests = []
    if tests_dir.is_dir():
        for path in sorted(tests_dir.glob('test_*.py')):
            py_tests.append(_index_python_test(path, repo))
        for path in sorted([*tests_dir.glob('test_*.cjs'), *tests_dir.glob('test_*.mjs')]):
            js_tests.append(_index_js_test(path, repo))
    unique_py_names, unique_js_names = _collect_unique_basenames(repo)
    return {
        'py_tests': py_tests,
        'js_tests': js_tests,
        'unique_py_names': unique_py_names,
        'unique_js_names': unique_js_names,
        'web_reverse': _build_web_reverse_graph(repo),
    }


def _expand_web_dependents(rel_path, reverse_graph):
    seen = {rel_path}
    queue = deque([rel_path])
    while queue:
        cur = queue.popleft()
        for nxt in reverse_graph.get(cur, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _match_python_source(rel_path, repo, index, py_targets, js_targets):
    basename = posixpath.basename(rel_path)
    stem = Path(rel_path).stem
    parts = Path(rel_path).with_suffix('').parts
    pkg_module = '.'.join(parts[:-1]) if parts and parts[-1] == '__init__' else '.'.join(parts)
    is_package_file = len(parts) > 1 and (repo / parts[0] / '__init__.py').is_file()
    is_unique_name = basename in index['unique_py_names']
    path_suffix = '/'.join(Path(rel_path).parts[-2:]) if len(Path(rel_path).parts) >= 2 else rel_path

    for entry in index['py_tests']:
        if rel_path in entry['exact_paths']:
            py_targets.add(entry['path'])
            continue
        if pkg_module and (pkg_module in entry['modules'] or pkg_module in entry['string_modules']):
            py_targets.add(entry['path'])
            continue
        if any(ep.endswith('/' + path_suffix) for ep in entry['exact_paths']):
            py_targets.add(entry['path'])
            continue
        if not is_package_file:
            if stem in entry['modules'] or stem in entry['string_modules'] or basename in entry['basenames']:
                py_targets.add(entry['path'])
                continue
        elif is_unique_name and basename in entry['basenames']:
            py_targets.add(entry['path'])

    for entry in index['js_tests']:
        if rel_path in entry['exact_paths']:
            js_targets.add(entry['path'])


def _match_harness_file(rel_path, index, py_targets, js_targets):
    harness_markers = {'isolate', 'isolate.py', 'select_tests', 'select_tests.py', 'sitecustomize'}
    for entry in index['py_tests']:
        name = posixpath.basename(entry['path'])
        if name.startswith('test_harness'):
            py_targets.add(entry['path'])
        elif rel_path.endswith('.py') and (
            entry['modules'] & harness_markers
            or entry['string_modules'] & harness_markers
            or entry['basenames'] & harness_markers
            or rel_path in entry['exact_paths']
        ):
            py_targets.add(entry['path'])
    for entry in index['js_tests']:
        if rel_path in entry['exact_paths']:
            js_targets.add(entry['path'])


def _match_frontend_source(rel_path, index, py_targets, js_targets):
    related_paths = _expand_web_dependents(rel_path, index['web_reverse'])
    for candidate in related_paths:
        basename = posixpath.basename(candidate)
        is_legacy = candidate.startswith('web/src/legacy/')
        is_unique_name = basename in index['unique_js_names']
        for entry in index['js_tests']:
            if candidate in entry['exact_paths']:
                js_targets.add(entry['path'])
            elif is_legacy and basename in entry['legacy_names']:
                js_targets.add(entry['path'])
            elif is_unique_name and basename in entry['basenames']:
                js_targets.add(entry['path'])
    for entry in index['py_tests']:
        if rel_path in entry['exact_paths']:
            py_targets.add(entry['path'])


def select_tests(changed_files, repo=REPO, index=None):
    """Map changed repo paths to sorted Python and JS test file lists."""
    if index is None:
        index = build_test_index(repo)

    py_targets = set()
    js_targets = set()

    for raw in changed_files:
        rel_path = normalize_repo_path(raw, repo=repo)
        if not rel_path:
            continue

        # 1. Direct test files.
        if rel_path.startswith('tests/test_') and rel_path.endswith('.py'):
            py_targets.add(rel_path)
            continue
        if rel_path.startswith('tests/test_') and rel_path.endswith(('.cjs', '.mjs')):
            js_targets.add(rel_path)
            continue

        # 2. Pure markdown docs are ignored; generated/build/macOS artifacts match only by exact path.
        if rel_path.endswith('.md'):
            continue
        if is_ignored_artifact(rel_path):
            for entry in index['py_tests']:
                if rel_path in entry['exact_paths']:
                    py_targets.add(entry['path'])
            for entry in index['js_tests']:
                if rel_path in entry['exact_paths']:
                    js_targets.add(entry['path'])
            continue

        # 3. Harness files.
        if rel_path.startswith('tests/harness/'):
            _match_harness_file(rel_path, index, py_targets, js_targets)
            continue

        # 4. Python source files.
        if rel_path.endswith('.py'):
            _match_python_source(rel_path, repo, index, py_targets, js_targets)
            continue

        # 5. Frontend or JS/CSS source files.
        if rel_path.startswith('web/') or rel_path.endswith(_FRONTEND_EXTS):
            _match_frontend_source(rel_path, index, py_targets, js_targets)
            continue

        # 6. Fallback exact path match for other files (e.g. hooks.json, shell scripts).
        for entry in index['py_tests']:
            if rel_path in entry['exact_paths']:
                py_targets.add(entry['path'])
        for entry in index['js_tests']:
            if rel_path in entry['exact_paths']:
                js_targets.add(entry['path'])

    return {
        'py': sorted(py_targets),
        'js': sorted(js_targets),
    }


def _run_suite(repo, suite, targets, capture=False):
    cmd = [sys.executable, str(repo / 'tests' / 'harness' / 'isolate.py'), suite, *targets]
    if capture:
        proc = subprocess.run(cmd, cwd=repo, stdout=sys.stderr, stderr=sys.stderr)
        return proc.returncode
    proc = subprocess.run(cmd, cwd=repo)
    return proc.returncode


def main(argv=None, repo=REPO):
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[0])
    parser.add_argument('--list', action='store_true', help='print matched tests without running them')
    parser.add_argument('--json', action='store_true', help='emit machine-readable JSON output')
    parser.add_argument('--base', default=None, help='git base ref (computes git diff REF...HEAD + working tree)')
    parser.add_argument('files', nargs='*', help='optional explicit changed file paths')
    args = parser.parse_args(argv)

    if args.files:
        changed = sorted({normalize_repo_path(f, repo=repo) for f in args.files if normalize_repo_path(f, repo=repo)})
    else:
        try:
            changed = discover_changed_files(repo=repo, base=args.base)
        except RuntimeError as exc:
            print(f'select_tests: {exc}', file=sys.stderr)
            return 2

    selected = select_tests(changed, repo=repo)
    py_targets = selected['py']
    js_targets = selected['js']

    if args.list:
        if args.json:
            print(json.dumps({
                'changed_files': changed,
                'py': py_targets,
                'js': js_targets,
            }, indent=2))
            return 0
        print(f'test-changed: {len(changed)} changed file(s) -> {len(py_targets)} python, {len(js_targets)} js')
        if not py_targets and not js_targets:
            print('test-changed: no affected tests for current changes')
            return 0
        for item in (*py_targets, *js_targets):
            print(item)
        return 0

    if not args.json:
        print(f'test-changed: {len(changed)} changed file(s) -> {len(py_targets)} python, {len(js_targets)} js', flush=True)
        if not py_targets and not js_targets:
            print('test-changed: no affected tests for current changes', flush=True)
            return 0

    rc = 0
    if py_targets:
        code = _run_suite(repo, 'py', py_targets, capture=args.json)
        if code != 0:
            rc = code
    if js_targets:
        code = _run_suite(repo, 'js', js_targets, capture=args.json)
        if code != 0:
            rc = code

    if args.json:
        print(json.dumps({
            'changed_files': changed,
            'py': py_targets,
            'js': js_targets,
            'returncode': rc,
        }, indent=2))
    return rc


if __name__ == '__main__':
    sys.exit(main())
