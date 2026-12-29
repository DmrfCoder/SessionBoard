"""App-bundle assembly, immutable runtime installation, pruning, and rollback.

Implements the app-mode runtime layout from docs/design/macos-app.md (sections 2 & 3):
- Bundle payload/plugins/python assembly with SHA-256 manifests.
- Idempotent installation & atomic version switching into `<data_dir>/runtime/`:
  - `runtime/releases/<content_hash>/`
  - `runtime/python/<python_hash>/`
  - `runtime/interpreter`
  - `runtime-location.json` (schema 2 / schema_version 2)
  - `service-owner.json` (`owner: "app"`)
- Retention of current + previous version with pruning of older snapshots.
- Atomic rollback to the previous version when an upgraded service fails health checks.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True

from tatai import identity
from tatai.install import guards, rename_switch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / 'scripts'


def _ensure_scripts_on_path():
    scripts_str = str(SCRIPTS_DIR)
    if scripts_str not in sys.path:
        sys.path.insert(1, scripts_str)


_ensure_scripts_on_path()

import project_install as install  # noqa: E402
import service_control as control  # noqa: E402
import service_runtime  # noqa: E402

APP_BUNDLE_SCHEMA = 1
PYTHON_MANIFEST_SCHEMA = 1
RUNTIME_LOCATOR_SCHEMA = 2
DEFAULT_INTERPRETER_REL = 'bin/python3'
REQUIRED_PAYLOAD_SCRIPTS = (
    'scripts/server.py',
    'scripts/service_control.py',
    'scripts/service_runtime.py',
)
PLUGIN_GLOB_PREFIX = 'session-board'
PLUGIN_GLOB_PREFIXES = ('session-board', 'tatai', 'tower')
_EXISTING_INSTALL_MARKERS = (
    'auth-settings.json',
    'board-state.sqlite3',
    'observed-sessions.json',
    'runtime-location.json',
)

# Mach-O CPU type constants for pure-Python architecture detection (no subprocess needed).
_MACHO_CPU_TYPES = {
    0x0100000C: 'arm64',
    0x01000007: 'x86_64',
    0x00000007: 'i386',
    0x0000000C: 'arm',
}


class AppInstallError(install.InstallError):
    """Raised when bundle assembly, app runtime installation, or rollback fails."""


class ActiveTeamRunsError(AppInstallError, guards.ActiveTeamRunsError):
    """Raised when active multi-agent team runs block an install or upgrade."""


def _attach_active_team_guard(result, active_runs):
    result['active_team_runs'] = list(active_runs)
    if active_runs:
        result['active_team_warning'] = guards.format_active_team_warning(active_runs)
    return result


def detect_macho_architectures(path):
    """Inspect a binary or script header in pure Python and return architecture tags."""
    path = Path(path)
    try:
        with path.open('rb') as stream:
            head = stream.read(4096)
    except OSError:
        return ['unknown']
    if len(head) < 4:
        return ['unknown']
    if head.startswith(b'#!'):
        return ['shim']
    magic_be = struct.unpack('>I', head[:4])[0]
    magic_le = struct.unpack('<I', head[:4])[0]
    # Universal (FAT) Mach-O: 32-bit header (0xCAFEBABE) or 64-bit header (0xCAFEBABF).
    if magic_be in (0xCAFEBABE, 0xCAFEBABF) and len(head) >= 8:
        nfat = struct.unpack('>I', head[4:8])[0]
        entry_size = 20 if magic_be == 0xCAFEBABE else 32
        archs = []
        for idx in range(min(nfat, 16)):
            offset = 8 + idx * entry_size
            if offset + 4 > len(head):
                break
            cputype = struct.unpack('>I', head[offset:offset + 4])[0]
            name = _MACHO_CPU_TYPES.get(cputype, hex(cputype))
            if name not in archs:
                archs.append(name)
        return archs or ['universal']
    # Thin Mach-O (64-bit or 32-bit, little-endian or big-endian).
    if magic_le in (0xFEEDFACF, 0xFEEDFACE) and len(head) >= 8:
        cputype = struct.unpack('<I', head[4:8])[0]
        return [_MACHO_CPU_TYPES.get(cputype, hex(cputype))]
    if magic_be in (0xFEEDFACF, 0xFEEDFACE) and len(head) >= 8:
        cputype = struct.unpack('>I', head[4:8])[0]
        return [_MACHO_CPU_TYPES.get(cputype, hex(cputype))]
    return ['unknown']


def _validate_relative_path(rel_path, label):
    if not isinstance(rel_path, str) or not rel_path or '\x00' in rel_path or '\n' in rel_path or '\r' in rel_path:
        raise AppInstallError(label + ' must be a non-empty single-line relative path')
    parts = Path(rel_path).parts
    if Path(rel_path).is_absolute() or any(part in ('', '.', '..') for part in parts):
        raise AppInstallError(label + ' must stay inside its root directory: ' + rel_path)
    return Path(*parts).as_posix()


def _validate_internal_symlink(root, link_path, target):
    """Ensure a symlink uses a relative target that never escapes `root`."""
    if not isinstance(target, str) or not target or '\x00' in target:
        raise AppInstallError('Invalid symlink target in Python runtime')
    if os.path.isabs(target):
        raise AppInstallError('Python runtime contains an absolute symlink: ' + str(link_path.relative_to(root)))
    root_resolved = Path(root).resolve()
    # Lexical parent resolution (works even before target exists during staging).
    combined = os.path.normpath(os.path.join(str(link_path.parent.resolve()), target))
    combined_path = Path(combined)
    if combined_path != root_resolved and root_resolved not in combined_path.parents:
        raise AppInstallError('Python runtime symlink escapes root: ' + str(link_path.relative_to(root)))
    if link_path.exists():
        resolved = link_path.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise AppInstallError('Python runtime symlink resolves outside root: ' + str(link_path.relative_to(root)))


def _compute_python_hash(interpreter_rel, files, executables, symlinks):
    digest = hashlib.sha256()
    interp_bytes = interpreter_rel.encode('utf-8')
    digest.update(b'interpreter\x00')
    digest.update(len(interp_bytes).to_bytes(8, 'big'))
    digest.update(interp_bytes)
    digest.update(b'files\x00')
    exec_set = set(executables)
    for rel, content_hash in sorted(files.items()):
        encoded = rel.encode('utf-8')
        digest.update(len(encoded).to_bytes(8, 'big'))
        digest.update(encoded)
        digest.update(bytes.fromhex(content_hash))
        digest.update(b'\x01' if rel in exec_set else b'\x00')
    digest.update(b'symlinks\x00')
    for rel, target in sorted(symlinks.items()):
        rel_b = rel.encode('utf-8')
        tgt_b = target.encode('utf-8')
        digest.update(len(rel_b).to_bytes(8, 'big'))
        digest.update(rel_b)
        digest.update(len(tgt_b).to_bytes(8, 'big'))
        digest.update(tgt_b)
    return digest.hexdigest()


def _scan_python_tree(root, *, ignore_manifest=True):
    root = Path(root).resolve()
    if not root.is_dir() or root.is_symlink():
        raise AppInstallError('Python runtime directory does not exist: ' + str(root))
    files = {}
    executables = []
    symlinks = {}
    for directory, folders, names in os.walk(str(root), followlinks=False):
        dir_path = Path(directory)
        kept = []
        for name in sorted(folders):
            if name == '.DS_Store':
                continue
            path = dir_path / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                target = os.readlink(path)
                _validate_internal_symlink(root, path, target)
                symlinks[rel] = target
                continue
            kept.append(name)
        folders[:] = kept
        for name in sorted(names):
            if name == '.DS_Store':
                continue
            path = dir_path / name
            rel = path.relative_to(root).as_posix()
            if ignore_manifest and rel == 'runtime-manifest.json':
                continue
            if path.is_symlink():
                target = os.readlink(path)
                _validate_internal_symlink(root, path, target)
                symlinks[rel] = target
            elif path.is_file():
                files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
                if path.stat().st_mode & 0o111:
                    executables.append(rel)
            else:
                raise AppInstallError('Python runtime contains a non-regular entry: ' + rel)
    return dict(sorted(files.items())), sorted(executables), dict(sorted(symlinks.items()))


def python_runtime_manifest(python_root, *, interpreter=DEFAULT_INTERPRETER_REL, python_version=None):
    """Build a verifiable manifest for a relocatable Python runtime directory."""
    root = Path(python_root).resolve()
    interp_rel = _validate_relative_path(interpreter, 'Python interpreter path')
    files, executables, symlinks = _scan_python_tree(root, ignore_manifest=True)
    interp_path = root / interp_rel
    if not interp_path.exists():
        raise AppInstallError('Python runtime is missing interpreter: ' + interp_rel)
    resolved_interp = interp_path.resolve()
    if root not in resolved_interp.parents or not resolved_interp.is_file() or not os.access(resolved_interp, os.X_OK):
        raise AppInstallError('Python runtime interpreter is not an executable file under runtime root: ' + interp_rel)
    py_hash = _compute_python_hash(interp_rel, files, executables, symlinks)
    archs = detect_macho_architectures(resolved_interp)
    manifest = {
        'schema': PYTHON_MANIFEST_SCHEMA,
        'python_hash': py_hash,
        'interpreter': interp_rel,
        'architectures': archs,
        'files': files,
        'executables': executables,
        'symlinks': symlinks,
    }
    if python_version:
        manifest['python_version'] = str(python_version)
    return manifest


def validate_python_manifest(manifest):
    """Validate structure and self-consistency of a parsed `runtime-manifest.json`."""
    if not isinstance(manifest, dict):
        raise AppInstallError('Python runtime manifest must be a JSON object')
    interp_rel = _validate_relative_path(manifest.get('interpreter', ''), 'Python interpreter path')
    files = manifest.get('files')
    executables = manifest.get('executables', [])
    symlinks = manifest.get('symlinks', {})
    declared_hash = manifest.get('python_hash')
    if (not isinstance(files, dict) or not files
            or not isinstance(executables, list)
            or not isinstance(symlinks, dict)
            or not isinstance(declared_hash, str) or len(declared_hash) != 64):
        raise AppInstallError('Python runtime manifest is missing required fields')
    clean_files = {}
    for rel, digest in files.items():
        clean_rel = _validate_relative_path(rel, 'Python runtime file')
        if not isinstance(digest, str) or len(digest) != 64:
            raise AppInstallError('Invalid SHA-256 digest in Python runtime manifest: ' + clean_rel)
        clean_files[clean_rel] = digest
    clean_execs = sorted(_validate_relative_path(rel, 'Python executable entry') for rel in executables)
    clean_symlinks = {}
    for rel, target in symlinks.items():
        clean_rel = _validate_relative_path(rel, 'Python symlink entry')
        if not isinstance(target, str) or not target or os.path.isabs(target):
            raise AppInstallError('Invalid symlink target in Python runtime manifest: ' + clean_rel)
        clean_symlinks[clean_rel] = target
    expected_hash = _compute_python_hash(interp_rel, clean_files, clean_execs, clean_symlinks)
    if expected_hash != declared_hash:
        raise AppInstallError('Python runtime manifest hash mismatch')
    return {
        'schema': manifest.get('schema', PYTHON_MANIFEST_SCHEMA),
        'python_hash': declared_hash,
        'interpreter': interp_rel,
        'architectures': list(manifest.get('architectures') or []),
        'python_version': manifest.get('python_version'),
        'files': dict(sorted(clean_files.items())),
        'executables': clean_execs,
        'symlinks': dict(sorted(clean_symlinks.items())),
    }


def verify_python_runtime(root, manifest, *, ignore_manifest_file=False):
    """Verify every file hash, executable bit, and symlink in a Python runtime tree."""
    checked = validate_python_manifest(manifest)
    actual_files, actual_execs, actual_symlinks = _scan_python_tree(root, ignore_manifest=ignore_manifest_file)
    if actual_files != checked['files'] or actual_symlinks != checked['symlinks'] or actual_execs != checked['executables']:
        missing = sorted(set(checked['files']) - set(actual_files))
        extra = sorted(set(actual_files) - set(checked['files']))
        changed = sorted(k for k in set(actual_files) & set(checked['files']) if actual_files[k] != checked['files'][k])
        raise AppInstallError(
            'Python runtime verification failed at ' + str(root)
            + '; missing=' + str(missing[:5])
            + ', extra=' + str(extra[:5])
            + ', changed=' + str(changed[:5])
        )
    interp = (Path(root).resolve() / checked['interpreter']).resolve()
    if Path(root).resolve() not in interp.parents or not interp.is_file() or not os.access(interp, os.X_OK):
        raise AppInstallError('Python runtime interpreter is not executable: ' + str(interp))


def stage_python_runtime(source, target, manifest):
    """Atomically stage an immutable Python runtime snapshot into `target`."""
    source = Path(source).resolve()
    target = Path(target)
    checked = validate_python_manifest(manifest)
    if target.is_symlink():
        raise AppInstallError('Python runtime target must not be a symlink')
    if target.exists():
        verify_python_runtime(target, checked, ignore_manifest_file=False)
        return target / checked['interpreter']
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.staging-python-', dir=str(target.parent)))
    exec_set = set(checked['executables'])
    created_dirs = {temporary}
    no_follow = getattr(os, 'O_NOFOLLOW', 0)
    cloexec = getattr(os, 'O_CLOEXEC', 0)
    try:
        for rel, expected_hash in checked['files'].items():
            src_file = source / rel
            if src_file.is_symlink() or not src_file.is_file():
                raise AppInstallError('Python runtime source file missing or non-regular: ' + rel)
            body = src_file.read_bytes()
            if hashlib.sha256(body).hexdigest() != expected_hash:
                raise AppInstallError('Python runtime source content mismatch: ' + rel)
            dest = temporary / rel
            parent = dest.parent
            if parent not in created_dirs:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                created_dirs.add(parent)
            mode = 0o700 if rel in exec_set else 0o600
            fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | no_follow | cloexec, mode)
            try:
                os.fchmod(fd, mode)
                view = memoryview(body)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
            finally:
                os.close(fd)
        for rel, link_target in checked['symlinks'].items():
            dest = temporary / rel
            parent = dest.parent
            if parent not in created_dirs:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                created_dirs.add(parent)
            _validate_internal_symlink(temporary, dest, link_target)
            os.symlink(link_target, dest)
        temp_root = temporary.resolve()
        interp = (temp_root / checked['interpreter']).resolve()
        if temp_root not in interp.parents or not interp.is_file() or not os.access(interp, os.X_OK):
            raise AppInstallError('Python runtime interpreter is not executable: ' + str(interp))
        os.rename(temporary, target)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return target / checked['interpreter']


def assemble_bundle_payload(project_root, output_dir, *, app_version='0.0.0', compile_python=None):
    """Assemble `Contents/Resources/payload/` and its `manifest.json` from a checkout."""
    project = Path(project_root).resolve()
    out = Path(output_dir)
    if out.is_symlink():
        raise AppInstallError('Bundle payload output must not be a symlink')
    files = install.backend_manifest(project)
    content_hash = install.manifest_hash(files)
    version = service_runtime.build_version(project)
    if out.exists():
        shutil.rmtree(out)
    install.stage_tree(project, out, files)
    manifest = {
        'schema': APP_BUNDLE_SCHEMA,
        'version': version,
        'app_version': str(app_version or '0.0.0'),
        'manifest_hash': content_hash,
        'content_hash': content_hash,
        'files': files,
    }
    install.atomic_json(out / 'manifest.json', manifest)
    compiled = False
    if compile_python:
        py = Path(compile_python)
        if not py.is_file() or not os.access(py, os.X_OK):
            raise AppInstallError('Compile python is not executable: ' + str(py))
        targets = [str(out / d) for d in ('scripts', 'tatai') if (out / d).is_dir()]
        if targets:
            # Remove PYTHONDONTWRITEBYTECODE and PYTHONPYCACHEPREFIX, and clear
            # Apple Python's default sys.pycache_prefix so .pyc files land inside
            # the bundle's own payload/**/__pycache__/ directories.
            compile_env = {
                k: v for k, v in os.environ.items()
                if k not in ('PYTHONDONTWRITEBYTECODE', 'PYTHONPYCACHEPREFIX')
            }
            compile_script = (
                'import compileall, sys; '
                'sys.pycache_prefix = None; '
                'ok = all(compileall.compile_dir(p, force=True, quiet=1) for p in sys.argv[1:]); '
                'raise SystemExit(0 if ok else 1)'
            )
            # Pass -B so importing stdlib modules (like compileall) never rewrites
            # __pycache__ inside Contents/Resources/python after runtime-manifest.json
            # is hashed, while compileall.compile_dir() still writes .pyc into payload/.
            res = subprocess.run(
                [str(py), '-B', '-c', compile_script, *targets],
                capture_output=True,
                text=True,
                timeout=180,
                env=compile_env,
            )
            if res.returncode != 0:
                raise AppInstallError('Bytecode precompilation failed: ' + (res.stderr or res.stdout)[:400])
            compiled = True
    return {
        'output_dir': str(out),
        'version': version,
        'app_version': manifest['app_version'],
        'manifest_hash': content_hash,
        'file_count': len(files),
        'precompiled_pyc': compiled,
    }


def _is_owned_plugin_dir(name):
    """Recognize plugin directories declared by current identity or owned prefixes."""
    owned_names = {
        identity.CODEX_PLUGIN,
        identity.CLAUDE_PLUGIN,
        identity.ANTIGRAVITY_PLUGIN,
    }
    return name in owned_names or name.startswith(PLUGIN_GLOB_PREFIXES)


def assemble_bundle_plugins(project_root, output_dir):
    """Assemble `Contents/Resources/plugins/` for all owned host plugins cleanly from a checkout."""
    project = Path(project_root).resolve()
    plugins_src = project / 'plugins'
    out = Path(output_dir)
    if out.is_symlink():
        raise AppInstallError('Bundle plugins output must not be a symlink')
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(mode=0o755, parents=True, exist_ok=True)
    summary = {}
    if plugins_src.is_dir():
        for entry in sorted(plugins_src.iterdir()):
            if not _is_owned_plugin_dir(entry.name) or entry.is_symlink() or not entry.is_dir():
                continue
            files = install.file_manifest(entry, filtered=True)
            content_hash = install.manifest_hash(files)
            install.stage_tree(entry, out / entry.name, files)
            summary[entry.name] = {
                'content_hash': content_hash,
                'file_count': len(files),
            }
    install.atomic_json(out / 'plugins-manifest.json', {'schema': 1, 'plugins': summary})
    return {'output_dir': str(out), 'plugins': summary}


def validate_plugins_manifest(manifest):
    """Validate structure of `plugins/plugins-manifest.json`."""
    if not isinstance(manifest, dict):
        raise AppInstallError('plugins/plugins-manifest.json must be a JSON object')
    plugins = manifest.get('plugins')
    if not isinstance(plugins, dict):
        raise AppInstallError('plugins/plugins-manifest.json is missing plugins map')
    cleaned = {}
    for name, meta in sorted(plugins.items()):
        clean_name = _validate_relative_path(name, 'Plugin directory name')
        if '/' in clean_name or not _is_owned_plugin_dir(clean_name):
            raise AppInstallError('Unexpected plugin directory entry in plugins-manifest.json: ' + clean_name)
        if not isinstance(meta, dict):
            raise AppInstallError('Invalid plugin metadata in plugins-manifest.json: ' + clean_name)
        content_hash = meta.get('content_hash')
        file_count = meta.get('file_count')
        if (not isinstance(content_hash, str) or len(content_hash) != 64
                or not isinstance(file_count, int) or file_count < 0):
            raise AppInstallError('Invalid plugin digest metadata in plugins-manifest.json: ' + clean_name)
        cleaned[clean_name] = {
            'content_hash': content_hash,
            'file_count': file_count,
        }
    return {'schema': int(manifest.get('schema', 1)), 'plugins': cleaned}


def stage_bundle_plugins(bundle_plugins_dir, target_plugins_dir, plugins_manifest):
    """Atomically sync `Contents/Resources/plugins/` into `<data_dir>/runtime/plugins/`."""
    source = Path(bundle_plugins_dir).resolve()
    target = Path(target_plugins_dir)
    checked = validate_plugins_manifest(plugins_manifest)
    if target.is_symlink():
        raise AppInstallError('Runtime plugins directory must not be a symlink')
    if not source.is_dir() or source.is_symlink():
        raise AppInstallError('Bundle plugins directory does not exist: ' + str(source))

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.staging-plugins-', dir=str(target.parent)))
    os.chmod(temporary, 0o700)
    backup = None
    try:
        for name, meta in checked['plugins'].items():
            src_plugin = source / name
            if src_plugin.is_symlink() or not src_plugin.is_dir():
                raise AppInstallError('Bundled plugin source directory missing: ' + name)
            files = install.file_manifest(src_plugin, filtered=True)
            actual_hash = install.manifest_hash(files)
            if actual_hash != meta['content_hash'] or len(files) != meta['file_count']:
                raise AppInstallError('Bundled plugin content hash mismatch: ' + name)
            install.stage_tree(src_plugin, temporary / name, files)
        install.atomic_json(temporary / 'plugins-manifest.json', checked)
        if target.exists():
            backup = target.parent / ('.old-plugins-' + uuid.uuid4().hex[:8])
            os.rename(target, backup)
        try:
            os.rename(temporary, target)
        except BaseException:
            if backup is not None and backup.exists() and not target.exists():
                os.rename(backup, target)
            raise
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
    return sorted(checked['plugins'])


def assemble_bundle_python(python_src, output_dir, *, interpreter=DEFAULT_INTERPRETER_REL, python_version=None):
    """Copy a prepared relocatable Python runtime into `Contents/Resources/python/` with manifest."""
    src = Path(python_src).resolve()
    out = Path(output_dir)
    if out.is_symlink():
        raise AppInstallError('Bundle python output must not be a symlink')
    manifest = python_runtime_manifest(src, interpreter=interpreter, python_version=python_version)
    if out.exists():
        shutil.rmtree(out)
    stage_python_runtime(src, out, manifest)
    install.atomic_json(out / 'runtime-manifest.json', manifest)
    return {
        'output_dir': str(out),
        'python_hash': manifest['python_hash'],
        'interpreter': manifest['interpreter'],
        'architectures': manifest['architectures'],
        'file_count': len(manifest['files']),
    }


def create_local_python_shim(output_dir, *, target_python=None):
    """Create an offline, relocatable local Python shim directory for CI and tests."""
    out = Path(output_dir)
    if out.is_symlink():
        raise AppInstallError('Python shim output must not be a symlink')
    if out.exists():
        shutil.rmtree(out)
    bin_dir = out / 'bin'
    bin_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    fallback = str(target_python or sys.executable or '/usr/bin/python3')
    shim_path = bin_dir / 'python3'
    shim_script = (
        '#!/bin/sh\n'
        '# Relocatable local Python shim generated for offline CI and isolated bundle tests.\n'
        f'exec "${{TATAI_SHIM_PYTHON:-{fallback}}}" "$@"\n'
    )
    shim_path.write_text(shim_script, encoding='utf-8')
    os.chmod(shim_path, 0o755)
    manifest = python_runtime_manifest(out, interpreter=DEFAULT_INTERPRETER_REL, python_version='local-shim')
    install.atomic_json(out / 'runtime-manifest.json', manifest)
    return {
        'output_dir': str(out),
        'python_hash': manifest['python_hash'],
        'interpreter': manifest['interpreter'],
        'architectures': manifest['architectures'],
        'shim_target': fallback,
    }


def assemble_bundle(project_root, resources_dir, *, app_version='0.0.0', python_src=None,
                    use_local_python_shim=False, shim_python=None, compile_pyc=False):
    """Assemble payload, plugins, and optionally Python runtime inside `Contents/Resources/`."""
    res_dir = Path(resources_dir)
    res_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    python_result = None
    compile_interpreter = None
    if python_src:
        python_result = assemble_bundle_python(python_src, res_dir / 'python')
        if compile_pyc:
            compile_interpreter = res_dir / 'python' / python_result['interpreter']
    elif use_local_python_shim:
        python_result = create_local_python_shim(res_dir / 'python', target_python=shim_python)
    payload_result = assemble_bundle_payload(
        project_root,
        res_dir / 'payload',
        app_version=app_version,
        compile_python=compile_interpreter,
    )
    plugins_result = assemble_bundle_plugins(project_root, res_dir / 'plugins')
    return {
        'ok': True,
        'resources_dir': str(res_dir),
        'payload': payload_result,
        'plugins': plugins_result,
        'python': python_result,
    }


def read_bundle_manifests(bundle_resources_dir):
    """Read and validate `payload/manifest.json` and `python/runtime-manifest.json` from a bundle."""
    res_dir = Path(bundle_resources_dir).resolve()
    payload_dir = res_dir / 'payload'
    python_dir = res_dir / 'python'
    payload_manifest_path = payload_dir / 'manifest.json'
    python_manifest_path = python_dir / 'runtime-manifest.json'
    if payload_manifest_path.is_symlink() or not payload_manifest_path.is_file():
        raise AppInstallError('Bundle is missing payload/manifest.json: ' + str(payload_manifest_path))
    if python_manifest_path.is_symlink() or not python_manifest_path.is_file():
        raise AppInstallError('Bundle is missing python/runtime-manifest.json: ' + str(python_manifest_path))
    try:
        payload_manifest = json.loads(payload_manifest_path.read_text(encoding='utf-8'))
        python_manifest = json.loads(python_manifest_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise AppInstallError('Invalid bundle manifest JSON: ' + str(exc)) from exc
    if not isinstance(payload_manifest, dict):
        raise AppInstallError('payload/manifest.json must be a JSON object')
    files = payload_manifest.get('files')
    content_hash = payload_manifest.get('content_hash') or payload_manifest.get('manifest_hash')
    version = payload_manifest.get('version')
    if (not isinstance(files, dict) or not files
            or not isinstance(content_hash, str) or len(content_hash) != 64
            or not isinstance(version, str) or not version):
        raise AppInstallError('payload/manifest.json is missing required fields')
    for required in REQUIRED_PAYLOAD_SCRIPTS:
        if required not in files:
            raise AppInstallError('payload/manifest.json is missing required script: ' + required)
    if install.manifest_hash(files) != content_hash:
        raise AppInstallError('payload/manifest.json content_hash does not match its file list')
    checked_python = validate_python_manifest(python_manifest)
    plugins_dir = res_dir / 'plugins'
    checked_plugins = None
    if plugins_dir.exists():
        if plugins_dir.is_symlink() or not plugins_dir.is_dir():
            raise AppInstallError('Bundle plugins entry must be a regular directory: ' + str(plugins_dir))
        plugins_manifest_path = plugins_dir / 'plugins-manifest.json'
        if plugins_manifest_path.is_symlink():
            raise AppInstallError('Bundle plugins-manifest.json must not be a symlink')
        if plugins_manifest_path.is_file():
            try:
                raw_plugins_manifest = json.loads(plugins_manifest_path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise AppInstallError('Invalid bundle plugins-manifest.json: ' + str(exc)) from exc
            checked_plugins = validate_plugins_manifest(raw_plugins_manifest)
    return {
        'resources_dir': res_dir,
        'payload_dir': payload_dir,
        'python_dir': python_dir,
        'plugins_dir': plugins_dir if checked_plugins is not None else None,
        'payload': {
            'version': version,
            'app_version': str(payload_manifest.get('app_version') or '0.0.0'),
            'content_hash': content_hash,
            'manifest_hash': content_hash,
            'files': files,
        },
        'python': checked_python,
        'plugins': checked_plugins,
    }


def _read_json_regular(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _read_single_line_regular(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        raw = path.read_text(encoding='utf-8')
    except OSError:
        return None
    lines = raw.splitlines()
    if len(lines) != 1 or not lines[0]:
        return None
    return lines[0]


def _extract_dir_name_under(raw_path, parent_dir):
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        parent_resolved = Path(parent_dir).resolve()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            return None
        resolved = candidate.resolve()
        if parent_resolved not in resolved.parents:
            return None
        rel = resolved.relative_to(parent_resolved)
        return rel.parts[0] if rel.parts else None
    except OSError:
        return None


def _prune_runtime_directory(parent_dir, keep_names):
    removed = []
    if not parent_dir.is_dir() or parent_dir.is_symlink():
        return removed
    for entry in sorted(parent_dir.iterdir()):
        if entry.name in keep_names or entry.name.startswith('.staging-'):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        shutil.rmtree(entry)
        removed.append(entry.name)
    return removed


def _write_app_runtime_locator(data_dir, release_root, version, content_hash, *, python_path,
                               python_hash, installed_by, extra_fields=None):
    """Atomically write schema-2 runtime-location.json (with schema_version & python_hash) and runtime/interpreter."""
    data = Path(data_dir).resolve()
    py = install.validate_runtime_python(str(python_path), data_dir=data, app_mode=True)
    locator_value = {
        'schema': RUNTIME_LOCATOR_SCHEMA,
        'schema_version': RUNTIME_LOCATOR_SCHEMA,
        'root': str(release_root),
        'version': str(version),
        'content_hash': str(content_hash),
        'python': py,
        'python_hash': str(python_hash),
        'installed_by': str(installed_by),
    }
    if isinstance(extra_fields, dict):
        for k, v in extra_fields.items():
            if k not in locator_value and v is not None:
                locator_value[k] = v
    interp_path = install.interpreter_path(data)
    install.atomic_bytes(interp_path, (py + '\n').encode('utf-8'), 0o600)
    install.atomic_json(data / 'runtime-location.json', locator_value)
    return locator_value


_SEMVER_RE = re.compile(r'^[vV]?(\d+)\.(\d+)(?:\.(\d+))?(?:[-+].*)?$')


def parse_semver_tuple(raw):
    """Parse a dotted semantic version such as `'1.1.38'` into a comparable 3-int tuple; rejects hex hashes."""
    m = _SEMVER_RE.fullmatch(str(raw or '').strip())
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def validate_ota_identity(root):
    """Check the service contract without importing code from the update."""
    try:
        values = rename_switch.parse_python_identity(Path(root) / 'tatai' / 'identity.py')
    except (OSError, ValueError, rename_switch.RenameSwitchError) as exc:
        raise AppInstallError('更新包缺少有效的服务标识') from exc
    keys = ('SERVICE', 'DEFAULT_PORT', 'ENV_PORT', 'ENV_DATA_DIR', 'DATA_DIR_PARENT',
            'DATA_DIR_NAME', 'CODEX_PLUGIN', 'CLAUDE_PLUGIN', 'ANTIGRAVITY_PLUGIN')
    mismatch = [key for key in keys if values.get(key) != getattr(identity, key)]
    if mismatch:
        raise AppInstallError('更新包与当前应用的服务标识不匹配，已阻止切换（' + ', '.join(mismatch) + '）')


def _preserved_newer_ota_runtime(data_dir, *, bundle_version, expected_python_bin, expected_python_hash,
                                 bundle_id, clear_disabled):
    """Preserve an intact, compatible OTA runtime that is newer than the `.app` bundle on restart."""
    if clear_disabled and (data_dir / 'service-disabled.json').exists():
        return None
    locator = _read_json_regular(data_dir / 'runtime-location.json')
    if not locator or locator.get('source') != 'ota':
        return None
    if (locator.get('schema') != RUNTIME_LOCATOR_SCHEMA
            or locator.get('schema_version') != RUNTIME_LOCATOR_SCHEMA
            or locator.get('python_hash') != expected_python_hash):
        return None
    ota_root_str = locator.get('root')
    ota_hash = locator.get('content_hash')
    ota_version = locator.get('version')
    if not isinstance(ota_root_str, str) or not isinstance(ota_hash, str) or len(ota_hash) != 64:
        return None
    if parse_semver_tuple(ota_version) < parse_semver_tuple(bundle_version):
        return None
    ota_root = Path(ota_root_str)
    releases_root = (data_dir / 'runtime' / 'releases').resolve()
    try:
        ota_resolved = ota_root.resolve()
    except OSError:
        return None
    if ota_root.is_symlink() or releases_root not in ota_resolved.parents:
        return None
    try:
        validate_ota_identity(ota_resolved)
    except AppInstallError:
        return None
    if not (ota_resolved / 'scripts' / 'server.py').is_file():
        return None
    python_dir = data_dir / 'runtime' / 'python' / expected_python_hash
    if python_dir.is_symlink() or not python_dir.is_dir():
        return None
    if locator.get('python') != str(expected_python_bin):
        return None
    try:
        install.validate_runtime_python(str(expected_python_bin), data_dir=data_dir, app_mode=True)
    except install.InstallError:
        return None
    owner = _read_json_regular(data_dir / control.SERVICE_OWNER_FILE)
    if (not owner or owner.get('owner') != 'app'
            or owner.get('bundle_id') != bundle_id
            or not isinstance(owner.get('paused'), bool)):
        return None
    return {'locator': locator, 'owner': owner, 'release_root': ota_resolved}


def _is_fresh_install(data_dir):
    """True only when `<data_dir>` has no existing install or auth state markers (decisions.md D8)."""
    data = Path(data_dir)
    return not any((data / name).exists() or (data / name).is_symlink() for name in _EXISTING_INSTALL_MARKERS)


def _plugins_current(data_dir, expected_plugins_manifest):
    if expected_plugins_manifest is None:
        return True
    target_plugins = Path(data_dir) / 'runtime' / 'plugins'
    if target_plugins.is_symlink() or not target_plugins.is_dir():
        return False
    actual = _read_json_regular(target_plugins / 'plugins-manifest.json')
    if not actual or actual.get('plugins') != expected_plugins_manifest.get('plugins'):
        return False
    for name in expected_plugins_manifest.get('plugins', {}):
        entry = target_plugins / name
        if entry.is_symlink() or not entry.is_dir():
            return False
    return True


def _is_idempotent_current(data_dir, *, expected_release, expected_version, expected_content_hash,
                           expected_python_bin, expected_python_hash, bundle_id, clear_disabled,
                           expected_plugins_manifest=None):
    if clear_disabled and (data_dir / 'service-disabled.json').exists():
        return None
    locator = _read_json_regular(data_dir / 'runtime-location.json')
    if not locator:
        return None
    if (locator.get('schema') != RUNTIME_LOCATOR_SCHEMA
            or locator.get('schema_version') != RUNTIME_LOCATOR_SCHEMA
            or locator.get('content_hash') != expected_content_hash
            or locator.get('version') != expected_version
            or locator.get('python_hash') != expected_python_hash):
        return None
    if locator.get('root') != str(expected_release) or locator.get('python') != str(expected_python_bin):
        return None
    if expected_release.is_symlink() or not (expected_release / 'scripts' / 'server.py').is_file():
        return None
    python_dir = data_dir / 'runtime' / 'python' / expected_python_hash
    if python_dir.is_symlink() or not python_dir.is_dir():
        return None
    try:
        install.validate_runtime_python(str(expected_python_bin), data_dir=data_dir, app_mode=True)
    except install.InstallError:
        return None
    interp_line = _read_single_line_regular(install.interpreter_path(data_dir))
    if interp_line != str(expected_python_bin):
        return None
    owner = _read_json_regular(data_dir / control.SERVICE_OWNER_FILE)
    if (not owner or owner.get('owner') != 'app'
            or owner.get('bundle_id') != bundle_id
            or not isinstance(owner.get('paused'), bool)):
        return None
    if not _plugins_current(data_dir, expected_plugins_manifest):
        return None
    return {'locator': locator, 'owner': owner}


def _plugin_path_guard(path, root):
    """Reject redirected children, while allowing a lexical alias of the owned root itself."""
    path, root = Path(path), Path(root).resolve()
    boundary = root if root in path.parents else next(
        (parent for parent in path.parents if parent.resolve() == root), None)
    if boundary is None or '..' in path.parts:
        raise AppInstallError('Plugin path escapes owned root')
    for parent in (path, *path.parents):
        if parent == boundary:
            break
        if parent.is_symlink():
            raise AppInstallError('Plugin cache contains a symlink')


def _exchange_plugin_directories(staged, target):
    """Atomically exchange two existing directories; never leave the active cache absent."""
    import ctypes
    import errno
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        fn = libc.renameatx_np
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = fn(-2, os.fsencode(staged), -2, os.fsencode(target), 2)
    else:
        fn = libc.renameat2
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = fn(-100, os.fsencode(staged), -100, os.fsencode(target), 2)
    if result:
        code = ctypes.get_errno() or errno.EIO
        raise OSError(code, os.strerror(code))


def _refresh_host_plugin_cache(source, target, files, home):
    _plugin_path_guard(target, home)
    if target.exists() and install.file_manifest(target) == files:
        return False
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage = target.with_name('.staging-' + uuid.uuid4().hex)
    try:
        install.stage_tree(source, stage, files)
        _plugin_path_guard(target, home)
        if target.exists():
            _exchange_plugin_directories(stage, target)
        else:
            os.rename(stage, target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return True


def _sync_cached_host_plugin(data, plugins_root, home, *, claude=False):
    name = identity.CLAUDE_PLUGIN if claude else identity.CODEX_PLUGIN
    marketplace = identity.CLAUDE_MARKETPLACE if claude else identity.CODEX_MARKETPLACE
    for component in (name, marketplace):
        if not re.fullmatch(r'[A-Za-z0-9_-]+', component):
            raise AppInstallError('Invalid owned plugin identity')
    cache = home / ('.claude' if claude else '.codex') / 'plugins/cache' / marketplace / name
    _plugin_path_guard(cache, home)
    registration = home / 'plugins' / name
    owned = data / 'runtime/plugin-packages' / name
    registered = False
    if not claude:
        _plugin_path_guard(registration.parent, home)
        if registration.is_symlink():
            if owned not in registration.resolve().parents:
                raise AppInstallError('Refusing unrelated plugin registration')
            registered = True
        elif registration.exists():
            raise AppInstallError('Refusing unrelated plugin directory')
    if not cache.is_dir() and not registered:
        return {'ok': True, 'synced': False, 'reason': 'not_installed'}
    source = plugins_root / name
    if not source.is_dir():
        return {'ok': False, 'synced': False, 'reason': 'missing_package'}
    _plugin_path_guard(source, plugins_root)
    manifest_path = source / ('.claude-plugin' if claude else '.codex-plugin') / 'plugin.json'
    files = install.file_manifest(source)
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    version = manifest.get('version')
    if manifest.get('name') != name or not isinstance(version, str) or not re.fullmatch(r'[A-Za-z0-9._-]+', version) or version in {'.', '..'}:
        raise AppInstallError('Invalid owned plugin manifest')
    targets = []
    if cache.is_dir():
        for child in cache.iterdir():
            if child.name.startswith('.'):
                continue
            _plugin_path_guard(child, home)
            if child.is_dir():
                targets.append(child)
    if not claude and not targets:
        targets.append(cache / version)
    # Validate all targets before publishing any update.
    for target in targets:
        _plugin_path_guard(target, home)
        install.file_manifest(target) if target.exists() else None
    synced = False
    if not claude:
        snapshot = owned / install.manifest_hash(files)
        _plugin_path_guard(snapshot, data)
        install.stage_tree(source, snapshot, files)
    for target in targets:
        synced = _refresh_host_plugin_cache(source, target, files, home) or synced
    if not claude and (not registered or registration.resolve() != snapshot):
        registration.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = registration.with_name('.' + name + '.' + uuid.uuid4().hex)
        try:
            temporary.symlink_to(snapshot, target_is_directory=True)
            os.replace(temporary, registration)
        finally:
            if temporary.is_symlink():
                temporary.unlink()
        synced = True
    return {'ok': True, 'synced': synced}


def _refresh_codex_plugin_hook_trust(data, plugins_root, home):
    """Trust only the verified, synchronized Tower package, never discovered third-party hooks."""
    data, plugins_root, home = Path(data).resolve(), Path(plugins_root).resolve(), Path(home).resolve()
    name = identity.CODEX_PLUGIN
    if name != 'session-board':
        raise AppInstallError('Unexpected Codex plugin identity')
    source = plugins_root / name
    _plugin_path_guard(source, plugins_root)
    package = install.package_info(data, name, plugins_root=plugins_root)
    if Path(package['source']).resolve() != source.resolve():
        raise AppInstallError('Unexpected reviewed plugin source')
    files = package['files']
    hooks = json.loads((source / 'hooks/hooks.json').read_text(encoding='utf-8')).get('hooks')
    expected_command = '/bin/sh "${PLUGIN_ROOT}/scripts/run-python.sh" -B "${PLUGIN_ROOT}/scripts/hook_client.py"'
    if not isinstance(hooks, dict) or set(hooks) != {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'Stop', 'Interrupt'}:
        raise AppInstallError('Unexpected owned plugin hook events')
    if not {'hooks/hooks.json', 'scripts/run-python.sh', 'scripts/hook_client.py'}.issubset(files):
        raise AppInstallError('Incomplete reviewed hook package')
    for groups in hooks.values():
        if not isinstance(groups, list) or len(groups) != 1:
            raise AppInstallError('Unexpected owned hook groups')
        handlers = groups[0].get('hooks')
        if (not isinstance(handlers, list) or len(handlers) != 1
                or handlers[0].get('type') != 'command' or handlers[0].get('command') != expected_command):
            raise AppInstallError('Unreviewed plugin hook command')
    cache = home / '.codex/plugins/cache' / identity.CODEX_MARKETPLACE / name
    _plugin_path_guard(cache, home)
    # Discovery chooses the active cache version; all candidates must be owned and match the package.
    response = install.rpc('hooks/list', {'cwds': [str(data)], 'forceReload': True})
    roots = set()
    for group in response.get('data', []):
        if group.get('errors'):
            raise AppInstallError('Codex hook discovery failed')
        for hook in group.get('hooks', []):
            if hook.get('pluginId') != package['plugin_id']:
                continue
            path = Path(hook.get('sourcePath') or '')
            target = path.parent.parent
            _plugin_path_guard(target, home)
            path, target = path.resolve(), target.resolve()
            if target.parent != cache.resolve() or path != target / 'hooks/hooks.json':
                raise AppInstallError('Unowned Codex hook source')
            install._verify_tree(target, files)
            roots.add(target)
    if len(roots) != 1:
        raise AppInstallError('Owned Codex hooks were not uniquely discovered')
    package['installed_root'] = str(roots.pop())
    return {'hooks_trusted': install.trust_reviewed_hooks({
        'home': str(home), 'project_root': str(data), 'packages': [package],
    })}


def sync_registered_host_plugins(data_dir, *, plugins_root=None, home=None):
    """Best-effort synchronization only of already installed, project-owned host plugins."""
    data = Path(data_dir).resolve()
    home = Path(home).resolve() if home is not None else Path.home().resolve()
    root = Path(plugins_root).resolve() if plugins_root is not None else data / 'runtime/plugins'
    result = {}
    for host in ('codex', 'claude'):
        try:
            outcome = _sync_cached_host_plugin(data, root, home, claude=host == 'claude')
            if outcome.get('reason') != 'not_installed':
                result[host] = outcome
                if host == 'codex' and outcome.get('ok'):
                    try:
                        outcome.update(_refresh_codex_plugin_hook_trust(data, root, home))
                    except Exception as exc:
                        outcome.update(hooks_trust_skipped=True, hooks_trust_error=str(exc)[:500])
        except Exception as exc:
            result[host] = {'ok': False, 'synced': False, 'error': str(exc)[:500]}
    registration = data / 'antigravity-integration.json'
    if registration.is_file():
        try:
            saved = json.loads(registration.read_text(encoding='utf-8'))
            if isinstance(saved, dict) and saved.get('enabled'):
                source = root / identity.ANTIGRAVITY_PLUGIN
                if not source.is_dir():
                    result['antigravity'] = {'ok': False, 'synced': False, 'reason': 'missing_package'}
                else:
                    import antigravity_integration
                    result['antigravity'] = antigravity_integration.sync_if_stale(data, source=source, home=home)
        except Exception as exc:
            result['antigravity'] = {'ok': False, 'synced': False, 'error': str(exc)[:500]}
    return result


def install_or_upgrade_from_bundle(
    bundle_resources_dir,
    data_dir,
    *,
    bundle_id=control.DEFAULT_APP_BUNDLE_ID,
    installed_by=None,
    locked=False,
    prune_stale=True,
    clear_disabled=True,
    block_if_active_teams=False,
    home=None,
):
    """Sync bundled payload, plugins, & Python runtime into `<data_dir>/runtime/` atomically."""
    bundle = read_bundle_manifests(bundle_resources_dir)
    data = Path(data_dir).resolve()
    payload_info = bundle['payload']
    python_info = bundle['python']
    plugins_info = bundle['plugins']
    content_hash = payload_info['content_hash']
    python_hash = python_info['python_hash']
    version = payload_info['version']
    installer_tag = str(installed_by or payload_info['app_version'] or 'app')

    target_release = data / 'runtime' / 'releases' / content_hash
    target_python_dir = data / 'runtime' / 'python' / python_hash
    target_python_bin = target_python_dir / python_info['interpreter']

    # Fast-path idempotent check (zero disk copy or hashing when already up-to-date).
    fast = _is_idempotent_current(
        data,
        expected_release=target_release,
        expected_version=version,
        expected_content_hash=content_hash,
        expected_python_bin=target_python_bin,
        expected_python_hash=python_hash,
        bundle_id=bundle_id,
        clear_disabled=clear_disabled,
        expected_plugins_manifest=plugins_info,
    )
    if fast is not None:
        return _attach_active_team_guard({
            'ok': True,
            'host_plugins_synced': sync_registered_host_plugins(data, home=home),
            'changed': False,
            'skipped': True,
            'upgraded': False,
            'release_root': str(target_release),
            'version': version,
            'content_hash': content_hash,
            'python': str(target_python_bin),
            'python_hash': python_hash,
            'installed_by': fast['locator'].get('installed_by', installer_tag),
            'paused': bool(fast['owner'].get('paused', False)),
            'previous_release_root': None,
            'previous_python': None,
            'report_dir': None,
            'pruned': {'releases': [], 'python': []},
            'plugins_synced': sorted((plugins_info or {}).get('plugins', {})),
            'auth_enforce_initialized': False,
        }, guards.list_active_team_runs(data))

    # Do not downgrade a newer, intact OTA runtime when relaunching the same `.app` shell.
    preserved_ota = _preserved_newer_ota_runtime(
        data,
        bundle_version=payload_info.get('app_version') or version,
        expected_python_bin=target_python_bin,
        expected_python_hash=python_hash,
        bundle_id=bundle_id,
        clear_disabled=clear_disabled,
    )
    if preserved_ota is not None:
        loc = preserved_ota['locator']
        return _attach_active_team_guard({
            'ok': True,
            'host_plugins_synced': sync_registered_host_plugins(data, home=home),
            'changed': False,
            'skipped': True,
            'upgraded': False,
            'preserved_ota': True,
            'release_root': str(preserved_ota['release_root']),
            'version': str(loc.get('version') or version),
            'content_hash': str(loc.get('content_hash') or content_hash),
            'python': str(target_python_bin),
            'python_hash': python_hash,
            'installed_by': loc.get('installed_by', 'ota'),
            'paused': bool(preserved_ota['owner'].get('paused', False)),
            'previous_release_root': None,
            'previous_python': None,
            'report_dir': None,
            'pruned': {'releases': [], 'python': []},
            'plugins_synced': [],
            'auth_enforce_initialized': False,
        }, guards.list_active_team_runs(data))

    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_ctx = install.nullcontext() if locked else control.startup_lock(data, timeout=5)
    with lock_ctx:
        # Re-check under lock in case another process just completed the same sync.
        fast_locked = _is_idempotent_current(
            data,
            expected_release=target_release,
            expected_version=version,
            expected_content_hash=content_hash,
            expected_python_bin=target_python_bin,
            expected_python_hash=python_hash,
            bundle_id=bundle_id,
            clear_disabled=clear_disabled,
            expected_plugins_manifest=plugins_info,
        )
        if fast_locked is not None:
            return _attach_active_team_guard({
                'ok': True,
                'host_plugins_synced': sync_registered_host_plugins(data, home=home),
                'changed': False,
                'skipped': True,
                'upgraded': False,
                'release_root': str(target_release),
                'version': version,
                'content_hash': content_hash,
                'python': str(target_python_bin),
                'python_hash': python_hash,
                'installed_by': fast_locked['locator'].get('installed_by', installer_tag),
                'paused': bool(fast_locked['owner'].get('paused', False)),
                'previous_release_root': None,
                'previous_python': None,
                'report_dir': None,
                'pruned': {'releases': [], 'python': []},
                'plugins_synced': sorted((plugins_info or {}).get('plugins', {})),
                'auth_enforce_initialized': False,
            }, guards.list_active_team_runs(data))

        active_runs = guards.list_active_team_runs(data)
        if block_if_active_teams and active_runs:
            raise ActiveTeamRunsError(guards.format_active_team_warning(active_runs), runs=active_runs)

        fresh_install = _is_fresh_install(data)

        prev_locator = _read_json_regular(data / 'runtime-location.json')
        prev_owner = _read_json_regular(data / control.SERVICE_OWNER_FILE)
        preserved_paused = bool(prev_owner.get('paused', False)) if isinstance(prev_owner, dict) else False

        prev_release_root = prev_locator.get('root') if prev_locator else None
        prev_content_hash = (
            prev_locator.get('content_hash')
            or _extract_dir_name_under(prev_release_root, data / 'runtime' / 'releases')
        ) if prev_locator else None
        prev_python = prev_locator.get('python') if prev_locator else None
        prev_python_hash = (
            prev_locator.get('python_hash')
            or _extract_dir_name_under(prev_python, data / 'runtime' / 'python')
        ) if prev_locator else None

        # Stage immutable snapshots first (fail before mutating any live pointer!).
        install.stage_tree(bundle['payload_dir'], target_release, payload_info['files'])
        actual_version = service_runtime.build_version(target_release)
        if actual_version != version:
            raise AppInstallError('Staged payload version does not match manifest version')
        staged_python_bin = stage_python_runtime(bundle['python_dir'], target_python_dir, python_info)
        plugins_synced = []
        if plugins_info is not None and bundle['plugins_dir'] is not None:
            plugins_synced = stage_bundle_plugins(
                bundle['plugins_dir'],
                data / 'runtime' / 'plugins',
                plugins_info,
            )

        # Create backup & report directory before flipping pointers.
        report_name = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '-app-install'
        report_dir = data / 'install-reports' / report_name
        report_dir.mkdir(mode=0o700, parents=True)
        install._backup(data / 'runtime-location.json', report_dir, 'runtime-location-before.json')
        install._backup(install.interpreter_path(data), report_dir, 'interpreter-before')
        install._backup(data / control.SERVICE_OWNER_FILE, report_dir, 'service-owner-before.json')

        # Atomically switch locator, interpreter, and owner marker.
        _write_app_runtime_locator(
            data,
            target_release,
            version,
            content_hash,
            python_path=staged_python_bin,
            python_hash=python_hash,
            installed_by=installer_tag,
        )
        control.write_service_owner(data, owner='app', bundle_id=bundle_id, paused=preserved_paused)
        # decisions.md D8: fresh app installs enable local API authentication by default;
        # existing installations and explicit auth-settings.json files are never overwritten.
        if fresh_install:
            install.atomic_json(data / 'auth-settings.json', {'enforce': True})
        if clear_disabled:
            (data / 'service-disabled.json').unlink(missing_ok=True)

        pruned = {'releases': [], 'python': []}
        if prune_stale:
            keep_releases = {content_hash}
            if prev_content_hash:
                keep_releases.add(prev_content_hash)
            prev_rel_dir = _extract_dir_name_under(prev_release_root, data / 'runtime' / 'releases')
            if prev_rel_dir:
                keep_releases.add(prev_rel_dir)

            keep_pythons = {python_hash}
            if prev_python_hash:
                keep_pythons.add(prev_python_hash)
            prev_py_dir = _extract_dir_name_under(prev_python, data / 'runtime' / 'python')
            if prev_py_dir:
                keep_pythons.add(prev_py_dir)

            pruned['releases'] = _prune_runtime_directory(data / 'runtime' / 'releases', keep_releases)
            pruned['python'] = _prune_runtime_directory(data / 'runtime' / 'python', keep_pythons)

        upgraded = bool(
            prev_release_root is not None
            and (
                prev_release_root != str(target_release)
                or (prev_python is not None and prev_python != str(staged_python_bin))
            )
        )
        result = _attach_active_team_guard({
            'ok': True,
            'host_plugins_synced': sync_registered_host_plugins(data, home=home),
            'schema': 1,
            'action': 'app-install',
            'changed': True,
            'skipped': False,
            'upgraded': upgraded,
            'release_root': str(target_release),
            'version': version,
            'content_hash': content_hash,
            'python': str(staged_python_bin),
            'python_hash': python_hash,
            'installed_by': installer_tag,
            'bundle_id': bundle_id,
            'paused': preserved_paused,
            'previous_release_root': prev_release_root,
            'previous_content_hash': prev_content_hash,
            'previous_python': prev_python,
            'previous_python_hash': prev_python_hash,
            'report_dir': str(report_dir),
            'pruned': pruned,
            'plugins_synced': plugins_synced,
            'auth_enforce_initialized': bool(fresh_install),
            'installed_at': time.time(),
        }, active_runs)
        install.atomic_json(report_dir / 'report.json', result)
        return result


def _latest_app_install_report(data_dir):
    reports_root = Path(data_dir) / 'install-reports'
    if not reports_root.is_dir():
        return None
    candidates = [
        entry for entry in reports_root.iterdir()
        if entry.is_dir() and not entry.is_symlink()
        and entry.name.endswith('-app-install')
        and (entry / 'runtime-location-before.json').is_file()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates[0]


def rollback_app_runtime(data_dir, report_dir=None, *, locked=False):
    """Atomically roll back `runtime-location.json` and `runtime/interpreter` to the previous release."""
    data = Path(data_dir).resolve()
    lock_ctx = install.nullcontext() if locked else control.startup_lock(data, timeout=5)
    with lock_ctx:
        target_report = Path(report_dir).resolve() if report_dir is not None else _latest_app_install_report(data)
        if target_report is None or not target_report.is_dir() or target_report.is_symlink():
            raise AppInstallError('No app-install report with a previous version is available for rollback')
        saved_locator_path = target_report / 'runtime-location-before.json'
        if saved_locator_path.is_symlink() or not saved_locator_path.is_file():
            raise AppInstallError('No previous runtime-location backup found in ' + str(target_report))
        saved_bytes = saved_locator_path.read_bytes()
        try:
            prev_locator = json.loads(saved_bytes.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AppInstallError('Backed-up runtime-location-before.json is invalid JSON') from exc
        if not isinstance(prev_locator, dict) or not isinstance(prev_locator.get('root'), str):
            raise AppInstallError('Backed-up runtime-location-before.json is missing root')

        prev_root = Path(prev_locator['root']).resolve()
        releases_root = (data / 'runtime' / 'releases').resolve()
        if releases_root not in prev_root.parents or not (prev_root / 'scripts' / 'server.py').is_file():
            raise AppInstallError('Previous release directory is missing or outside runtime/releases: ' + str(prev_root))

        saved_interp_path = target_report / 'interpreter-before'
        restored_python = None
        if saved_interp_path.is_file() and not saved_interp_path.is_symlink():
            restored_python = _read_single_line_regular(saved_interp_path)
        if not restored_python and isinstance(prev_locator.get('python'), str):
            restored_python = prev_locator['python']
        if restored_python:
            py_path = Path(restored_python)
            if not py_path.is_absolute() or not py_path.exists() or not os.access(py_path.resolve(), os.X_OK):
                raise AppInstallError('Previous Python interpreter is missing or not executable: ' + restored_python)

        failed_locator = _read_json_regular(data / 'runtime-location.json') or {}

        # Restore interpreter and locator atomically.
        interp_path = install.interpreter_path(data)
        if restored_python:
            install.atomic_bytes(interp_path, (restored_python + '\n').encode('utf-8'), 0o600)
        else:
            interp_path.unlink(missing_ok=True)
        install.atomic_bytes(data / 'runtime-location.json', saved_bytes, 0o600)

        rollback_record = {
            'ok': True,
            'rolled_back_at': time.time(),
            'report_dir': str(target_report),
            'failed_release_root': failed_locator.get('root'),
            'failed_content_hash': failed_locator.get('content_hash'),
            'failed_python': failed_locator.get('python'),
            'release_root': str(prev_root),
            'version': prev_locator.get('version') or service_runtime.build_version(prev_root),
            'content_hash': prev_locator.get('content_hash') or prev_root.name,
            'python': restored_python,
            'python_hash': prev_locator.get('python_hash') or _extract_dir_name_under(restored_python, data / 'runtime' / 'python'),
        }
        install.atomic_json(target_report / 'app-rollback.json', rollback_record)
        return rollback_record


def stage_and_activate_ota_runtime(
    staging_root,
    data_dir,
    *,
    expected_content_hash,
    release_version,
    ota_build=0,
    published_at='',
    bundle_id=control.DEFAULT_APP_BUNDLE_ID,
    block_if_active_teams=True,
    prune_stale=True,
    locked=False,
    home=None,
):
    """Stage a verified OTA payload+plugins tree and atomically switch `runtime-location.json`.

    Writes a standard `-app-install` backup report so `rollback_app_runtime()` and the macOS
    menu bar `ServiceSupervisor` automatic rollback work identically for OTA upgrades.
    """
    stage_dir = Path(staging_root).resolve()
    payload_dir = stage_dir / 'payload'
    payload_manifest_path = payload_dir / 'manifest.json'
    if payload_manifest_path.is_symlink() or not payload_manifest_path.is_file():
        raise AppInstallError('OTA staging payload is missing manifest.json')
    try:
        payload_manifest = json.loads(payload_manifest_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise AppInstallError('Invalid OTA payload manifest.json: ' + str(exc)) from exc
    files = payload_manifest.get('files') if isinstance(payload_manifest, dict) else None
    content_hash = payload_manifest.get('content_hash') or payload_manifest.get('manifest_hash') if isinstance(payload_manifest, dict) else None
    if (not isinstance(files, dict) or not files
            or not isinstance(content_hash, str) or len(content_hash) != 64
            or content_hash != expected_content_hash):
        raise AppInstallError('OTA payload manifest hash does not match signed release metadata')
    for required in REQUIRED_PAYLOAD_SCRIPTS:
        if required not in files:
            raise AppInstallError('OTA payload manifest is missing required script: ' + required)
    if install.manifest_hash(files) != content_hash:
        raise AppInstallError('OTA payload manifest content_hash does not match its file list')

    if 'tatai/identity.py' not in files:
        raise AppInstallError('更新包清单缺少服务标识')
    validate_ota_identity(payload_dir)

    plugins_dir = stage_dir / 'plugins'
    checked_plugins = None
    if plugins_dir.exists():
        if plugins_dir.is_symlink() or not plugins_dir.is_dir():
            raise AppInstallError('OTA plugins entry must be a regular directory')
        pm_path = plugins_dir / 'plugins-manifest.json'
        if pm_path.is_file() and not pm_path.is_symlink():
            checked_plugins = validate_plugins_manifest(json.loads(pm_path.read_text(encoding='utf-8')))

    data = Path(data_dir).resolve()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    target_release = data / 'runtime' / 'releases' / content_hash
    lock_ctx = install.nullcontext() if locked else control.startup_lock(data, timeout=5)
    with lock_ctx:
        active_runs = guards.list_active_team_runs(data)
        if block_if_active_teams and active_runs:
            raise ActiveTeamRunsError(guards.format_active_team_warning(active_runs), runs=active_runs)

        prev_locator = _read_json_regular(data / 'runtime-location.json') or {}
        prev_owner = _read_json_regular(data / control.SERVICE_OWNER_FILE) or {}
        python_path = prev_locator.get('python') or _read_single_line_regular(install.interpreter_path(data))
        if not python_path:
            raise AppInstallError('Cannot activate OTA update without an existing app Python runtime')
        python_hash = (
            prev_locator.get('python_hash')
            or _extract_dir_name_under(python_path, data / 'runtime' / 'python')
            or 'app-python'
        )
        prev_release_root = prev_locator.get('root')
        prev_content_hash = (
            prev_locator.get('content_hash')
            or _extract_dir_name_under(prev_release_root, data / 'runtime' / 'releases')
        )

        install.stage_tree(payload_dir, target_release, files)
        plugins_synced = []
        if checked_plugins is not None:
            plugins_synced = stage_bundle_plugins(plugins_dir, data / 'runtime' / 'plugins', checked_plugins)

        report_name = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '-app-install'
        report_dir = data / 'install-reports' / report_name
        report_dir.mkdir(mode=0o700, parents=True)
        install._backup(data / 'runtime-location.json', report_dir, 'runtime-location-before.json')
        install._backup(install.interpreter_path(data), report_dir, 'interpreter-before')
        install._backup(data / control.SERVICE_OWNER_FILE, report_dir, 'service-owner-before.json')

        _write_app_runtime_locator(
            data,
            target_release,
            str(release_version),
            content_hash,
            python_path=python_path,
            python_hash=python_hash,
            installed_by=f'ota-{release_version}',
            extra_fields={
                'source': 'ota',
                'ota_build': int(ota_build or 0),
                'ota_published_at': str(published_at or ''),
            },
        )
        if prev_owner.get('owner') == 'app':
            control.write_service_owner(
                data,
                owner='app',
                bundle_id=prev_owner.get('bundle_id') or bundle_id,
                paused=bool(prev_owner.get('paused', False)),
            )

        pruned_releases = []
        if prune_stale:
            keep = {content_hash}
            if prev_content_hash:
                keep.add(prev_content_hash)
            prev_dir = _extract_dir_name_under(prev_release_root, data / 'runtime' / 'releases')
            if prev_dir:
                keep.add(prev_dir)
            pruned_releases = _prune_runtime_directory(data / 'runtime' / 'releases', keep)

        pending_switch = {
            'release_root': str(target_release),
            'python': str(python_path),
            'version': str(release_version),
            'content_hash': content_hash,
            'report_dir': str(report_dir),
            'previous_release_root': prev_release_root,
            'requested_at': time.time(),
        }
        install.atomic_json(data / 'runtime' / 'pending-ota-switch.json', pending_switch)

        result = _attach_active_team_guard({
            'ok': True,
            'host_plugins_synced': sync_registered_host_plugins(data, home=home),
            'action': 'ota-install',
            'changed': prev_release_root != str(target_release),
            'upgraded': True,
            'release_root': str(target_release),
            'version': str(release_version),
            'content_hash': content_hash,
            'python': str(python_path),
            'python_hash': python_hash,
            'previous_release_root': prev_release_root,
            'report_dir': str(report_dir),
            'pruned': {'releases': pruned_releases},
            'plugins_synced': plugins_synced,
            'pending_switch': pending_switch,
            'installed_at': time.time(),
        }, active_runs)
        install.atomic_json(report_dir / 'report.json', result)
        return result


def read_runtime_status(data_dir):
    """Read current runtime locator, interpreter file, and service owner for diagnostics."""
    data = Path(data_dir).resolve()
    return {
        'data_dir': str(data),
        'locator': _read_json_regular(data / 'runtime-location.json'),
        'interpreter': _read_single_line_regular(install.interpreter_path(data)),
        'owner': _read_json_regular(data / control.SERVICE_OWNER_FILE),
        'disabled': (data / 'service-disabled.json').is_file(),
    }
