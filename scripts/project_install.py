"""Plan or install the split Topic/workflow plugins and their shared board runtime.

The default is read-only.  --apply uses the official plugin CLI/config RPCs,
preserves the existing data directory, and only replaces an idle, verified
LaunchAgent.  It never initializes or edits a workflow database.
"""

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

# Even a default plan must not mutate the source tree through Python imports.
sys.dont_write_bytecode = True

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

import service_control as control
from service_runtime import build_version


CODEX_MARKETPLACE = _identity.CODEX_MARKETPLACE if _identity else "personal"
PLUGIN_NAMES = (_identity.CODEX_PLUGIN,) if _identity else ("session-board",)
OLD_PLUGIN = f"{_identity.CODEX_PLUGIN}@{CODEX_MARKETPLACE}" if _identity else "session-board@personal"
PAYLOAD_DIRS = ("scripts", "assets", "tatai")
EXCLUDED = {"__pycache__", "cache", ".cache", "tests", "artifacts", "plugins", "node_modules", ".git"}
HASH_RE = re.compile(r"sha256:[0-9a-f]{64}(?:/sha256:[0-9a-f]{64})?$")
RUNTIME_LOCATOR_SCHEMA = 2


class InstallError(RuntimeError):
    pass


def _excluded(path):
    return any(part in EXCLUDED for part in path.parts) or path.suffix in {".pyc", ".pyo"} or path.name == ".DS_Store"


def file_manifest(root, directories=None, filtered=True):
    """Hash regular files only; never follow a source symlink out of the bundle."""
    root = Path(root).resolve()
    result = {}
    starts = [root / name for name in directories] if directories is not None else [root]
    for start in starts:
        if not start.exists():
            continue
        for directory, folders, names in os.walk(str(start), followlinks=False):
            directory = Path(directory)
            kept = []
            for name in sorted(folders):
                path = directory / name
                relative = path.relative_to(root)
                if filtered and _excluded(relative):
                    continue
                if path.is_symlink():
                    raise InstallError("Bundle contains a directory symlink: " + str(relative))
                kept.append(name)
            folders[:] = kept
            for name in sorted(names):
                path = directory / name
                relative = path.relative_to(root)
                if filtered and _excluded(relative):
                    continue
                if path.is_symlink() or not path.is_file():
                    raise InstallError("Bundle contains a non-regular file: " + str(relative))
                result[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(result.items()))


def manifest_hash(files):
    digest = hashlib.sha256()
    for relative, content_hash in sorted(files.items()):
        encoded = relative.encode()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(bytes.fromhex(content_hash))
    return digest.hexdigest()


def backend_manifest(project):
    files = file_manifest(project, PAYLOAD_DIRS)
    readme = project / "README.md"
    if readme.is_symlink() or not readme.is_file():
        raise InstallError("Shared runtime requires a regular README.md")
    files["README.md"] = hashlib.sha256(readme.read_bytes()).hexdigest()
    for required in ("scripts/server.py", "scripts/service_control.py", "scripts/service_runtime.py"):
        if required not in files:
            raise InstallError("Shared runtime is missing " + required)
    return dict(sorted(files.items()))


def package_info(project, name, *, plugins_root=None):
    project = Path(project)
    source = project / "plugins" / name
    if not source.exists() and not source.is_symlink() and plugins_root is not None:
        fallback = Path(plugins_root) / name
        if fallback.exists() or fallback.is_symlink():
            source = fallback
    if not source.is_dir() or source.is_symlink():
        raise InstallError("Expected a regular plugin source directory: " + str(source))
    files = file_manifest(source)
    try:
        manifest = json.loads((source / ".codex-plugin/plugin.json").read_text())
        version = manifest["version"]
        if manifest["name"] != name or not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", version):
            raise ValueError("name/version mismatch")
        json.loads((source / "hooks/hooks.json").read_text())["hooks"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InstallError("Invalid reviewed plugin package " + name + ": " + str(exc)) from exc
    if name == "codex-delivery-workflow" and ".mcp.json" in files:
        raise InstallError("The workflow plugin must not start a second companion MCP")
    return {"name": name, "plugin_id": name + "@" + CODEX_MARKETPLACE, "version": version,
            "source": str(source), "files": files, "content_hash": manifest_hash(files)}


def interpreter_path(data_dir):
    return Path(data_dir) / "runtime" / "interpreter"


def validate_runtime_python(python_path, data_dir=None, *, app_mode=False):
    if not isinstance(python_path, str) or not python_path or "\n" in python_path or "\r" in python_path:
        raise InstallError("Runtime python path must be a single-line absolute path")
    path = Path(python_path)
    if not path.is_absolute():
        raise InstallError("Runtime python path must be absolute: " + python_path)
    if app_mode:
        if data_dir is None:
            raise InstallError("App mode python validation requires data_dir")
        python_root = (Path(data_dir) / "runtime" / "python").resolve()
        resolved = path.resolve()
        if python_root not in resolved.parents:
            raise InstallError("App mode python must live under runtime/python: " + python_path)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise InstallError("App mode python is not an executable file: " + python_path)
    return str(path)


def build_runtime_locator(release_root, version, content_hash, *, python=None, installed_by=None,
                          data_dir=None, app_mode=False):
    py = validate_runtime_python(python or sys.executable, data_dir=data_dir, app_mode=app_mode)
    value = {
        "schema": RUNTIME_LOCATOR_SCHEMA,
        "root": str(release_root),
        "version": str(version),
        "content_hash": str(content_hash),
        "python": py,
    }
    if installed_by is not None:
        value["installed_by"] = str(installed_by)
    return value


def write_runtime_locator(data_dir, release_root, version, content_hash, *, python=None,
                          installed_by=None, app_mode=False, locator=None, report_dir=None):
    """Atomically write schema-2 runtime-location.json and runtime/interpreter."""
    data = Path(data_dir)
    loc_path = Path(locator) if locator is not None else data / "runtime-location.json"
    interp_path = interpreter_path(data)
    value = build_runtime_locator(
        release_root, version, content_hash,
        python=python, installed_by=installed_by, data_dir=data, app_mode=app_mode,
    )
    if report_dir is not None:
        _backup(loc_path, report_dir, "runtime-location-before.json")
        _backup(interp_path, report_dir, "interpreter-before")
    atomic_bytes(interp_path, (value["python"] + "\n").encode("utf-8"), 0o600)
    atomic_json(loc_path, value)
    return value


def make_plan(project, data, home, codex=True, *, python=None, installed_by=None, app_mode=False, plugins_root=None):
    """codex=False installs the shared runtime and service without the Codex plugin."""
    project, data, home = Path(project).resolve(), Path(data).resolve(), Path(home).resolve()
    files = backend_manifest(project)
    content_hash = manifest_hash(files)
    effective_plugins_root = Path(plugins_root).resolve() if plugins_root is not None else (data / "runtime" / "plugins")
    packages = [package_info(project, name, plugins_root=effective_plugins_root) for name in PLUGIN_NAMES] if codex else []
    for item in packages:
        item["snapshot"] = str(data / "runtime/plugin-packages" / item["name"] / item["content_hash"])
        item["registration"] = str(home / "plugins" / item["name"])
        item["installed_root"] = str(home / ".codex/plugins/cache/personal" / item["name"] / item["version"])
    plan = {"schema": 1, "action": "split-plugin-install", "project_root": str(project),
            "data_dir": str(data), "home": str(home), "service_label": control.LABEL,
            "port": control.PORT, "release_root": str(data / "runtime/releases" / content_hash),
            "release_hash": content_hash, "runtime_version": build_version(project), "files": files,
            "locator": str(data / "runtime-location.json"),
            "interpreter": str(interpreter_path(data)),
            "python": str(python or sys.executable),
            "marketplace": str(home / ".agents/plugins/marketplace.json"), "packages": packages,
            "app_restart_required": bool(packages), "codex_plugin": bool(packages)}
    if installed_by is not None:
        plan["installed_by"] = str(installed_by)
    if app_mode:
        plan["app_mode"] = True
    return plan


def atomic_bytes(path, body, mode=0o600):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, value):
    atomic_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def _verify_tree(root, expected):
    actual = file_manifest(root, filtered=False)
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        changed = sorted(key for key in set(actual) & set(expected) if actual[key] != expected[key])
        raise InstallError("Reviewed bundle mismatch at " + str(root) + "; missing=" + str(missing[:5])
                           + ", extra=" + str(extra[:5]) + ", changed=" + str(changed[:5]))


def stage_tree(source, target, files):
    """Publish a clean immutable snapshot, never overwrite a hash-addressed release."""
    source, target = Path(source), Path(target)
    if target.is_symlink():
        raise InstallError("Release target must not be a symlink")
    if target.exists():
        _verify_tree(target, files)
        return
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".staging-", dir=str(target.parent)))
    temp_root = temporary.resolve()
    created_dirs = {temporary}
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    try:
        for relative, expected_hash in files.items():
            path = source / relative
            if path.is_symlink() or not path.is_file():
                raise InstallError("Source file changed while staging: " + relative)
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise InstallError("Source file changed while staging: " + relative)
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != expected_hash:
                raise InstallError("Source content changed while staging: " + relative)
            dest = temporary / relative
            dest_resolved = dest.resolve()
            if temp_root not in dest_resolved.parents:
                raise InstallError("Unsafe relative path while staging: " + relative)
            parent = dest.parent
            if parent not in created_dirs:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                created_dirs.add(parent)
            mode = 0o700 if st.st_mode & 0o111 else 0o600
            fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | no_follow | cloexec, mode)
            try:
                os.fchmod(fd, mode)
                view = memoryview(body)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
            finally:
                os.close(fd)
        os.rename(temporary, target)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def _backup(path, report_dir, name):
    path = Path(path)
    if path.is_file() and not path.is_symlink():
        atomic_bytes(report_dir / name, path.read_bytes())


def register_packages(plan, report_dir):
    marketplace = Path(plan["marketplace"])
    if marketplace.is_symlink():
        raise InstallError("Personal marketplace must be a regular file")
    if marketplace.exists():
        registry = json.loads(marketplace.read_text())
        if registry.get("name") != "personal" or not isinstance(registry.get("plugins"), list):
            raise InstallError("Unexpected personal marketplace format")
    else:
        registry = {"name": "personal", "interface": {"displayName": "Personal"}, "plugins": []}
    _backup(marketplace, report_dir, "marketplace-before.json")
    changes = []
    for package in plan["packages"]:
        path, target = Path(package["registration"]), Path(package["snapshot"])
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = None
        if path.is_symlink():
            previous = os.readlink(path)
            old = path.resolve()
            owned_root = Path(plan["data_dir"]) / "runtime/plugin-packages" / package["name"]
            if old != target and owned_root not in old.parents:
                raise InstallError("Refusing to replace an unrelated plugin symlink: " + str(path))
        elif path.exists():
            raise InstallError("Refusing to replace an existing plugin directory: " + str(path))
        temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
        try:
            temporary.symlink_to(target, target_is_directory=True)
            os.replace(temporary, path)
        finally:
            if temporary.is_symlink():
                temporary.unlink()
        entry = {"name": package["name"], "source": {"source": "local", "path": "./plugins/" + package["name"]},
                 "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}, "category": "Productivity"}
        matches = [item for item in registry["plugins"] if item.get("name") == package["name"]]
        if len(matches) > 1:
            raise InstallError("Duplicate personal marketplace entries for " + package["name"])
        if matches:
            if matches[0].get("source") != entry["source"]:
                raise InstallError("Refusing to replace an unrelated marketplace plugin source")
        else:
            registry["plugins"].append(entry)
        changes.append({"path": str(path), "previous_target": previous, "target": str(target)})
    atomic_json(marketplace, registry)
    return changes


def snapshot_packages(plan, report_dir):
    """Record only this project's registrations before any package mutation."""
    marketplace = Path(plan['marketplace'])
    if marketplace.is_symlink():
        raise InstallError('Personal marketplace must be a regular file')
    registry = json.loads(marketplace.read_text()) if marketplace.exists() else {'name': 'personal', 'plugins': []}
    if registry.get('name') != 'personal' or not isinstance(registry.get('plugins'), list):
        raise InstallError('Unexpected personal marketplace format')
    snapshots = []
    for package in plan['packages']:
        if package['name'] not in PLUGIN_NAMES or package['plugin_id'] != package['name'] + '@personal':
            raise InstallError('Package rollback is restricted to this project')
        registration = Path(package['registration'])
        previous_target, previous_package = None, None
        if registration.is_symlink():
            previous_target = os.readlink(registration)
            old = registration.resolve()
            owned = (Path(plan['data_dir']) / 'runtime/plugin-packages' / package['name']).resolve()
            if owned not in old.parents:
                raise InstallError('Refusing an unrelated previous plugin registration')
            files = file_manifest(old)
            manifest = json.loads((old / '.codex-plugin/plugin.json').read_text())
            version = manifest.get('version')
            if (manifest.get('name') != package['name'] or not isinstance(version, str)
                    or not re.fullmatch(r'[A-Za-z0-9._-]+', version)
                    or manifest_hash(files) != old.name):
                raise InstallError('Previous plugin snapshot is not the reviewed immutable package')
            json.loads((old / 'hooks/hooks.json').read_text())['hooks']
            previous_package = dict(package, source=str(old), snapshot=str(old), files=files,
                version=version, content_hash=manifest_hash(files), installed_root=str(
                    Path(plan['home']) / '.codex/plugins/cache/personal' / package['name'] / version))
        elif registration.exists():
            raise InstallError('Refusing an existing plugin directory during rollback preflight')
        entries = [item for item in registry['plugins'] if item.get('name') == package['name']]
        if len(entries) > 1:
            raise InstallError('Duplicate personal marketplace entries for ' + package['name'])
        expected_source = {'source': 'local', 'path': './plugins/' + package['name']}
        if entries and entries[0].get('source') != expected_source:
            raise InstallError('Refusing an unrelated previous marketplace plugin source')
        snapshots.append({'name': package['name'], 'registration': str(registration),
            'expected_target': package['snapshot'], 'previous_target': previous_target,
            'previous_package': previous_package, 'previous_entry': entries[0] if entries else None})
    saved = {'marketplace_existed': marketplace.exists(), 'packages': snapshots}
    atomic_json(report_dir / 'packages-before.json', saved)
    return saved


def _rollback_registration(saved):
    path = Path(saved['registration'])
    if path.is_symlink():
        current = path.resolve()
        allowed = {Path(saved['expected_target']).resolve()}
        if saved['previous_package']:
            allowed.add(Path(saved['previous_package']['snapshot']).resolve())
        if current not in allowed:
            raise InstallError('Plugin registration changed concurrently; refusing rollback overwrite')
    elif path.exists():
        raise InstallError('Plugin registration became an unrelated directory')
    elif saved['previous_target'] is None:
        return
    if saved['previous_target'] is None:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name('.' + path.name + '.rollback-' + uuid.uuid4().hex)
    try:
        temporary.symlink_to(saved['previous_target'], target_is_directory=True)
        os.replace(temporary, path)
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def _rollback_marketplace(plan, saved):
    marketplace = Path(plan['marketplace'])
    if marketplace.is_symlink() or not marketplace.is_file():
        raise InstallError('Marketplace changed during package rollback')
    registry = json.loads(marketplace.read_text())
    if registry.get('name') != 'personal' or not isinstance(registry.get('plugins'), list):
        raise InstallError('Unexpected marketplace during package rollback')
    for item in saved['packages']:
        matching = [entry for entry in registry['plugins'] if entry.get('name') == item['name']]
        if len(matching) > 1:
            raise InstallError('Duplicate marketplace entries during package rollback')
        source = {'source': 'local', 'path': './plugins/' + item['name']}
        if matching and matching[0].get('source') != source:
            raise InstallError('Own marketplace source changed concurrently; refusing overwrite')
        if item['previous_entry'] is not None:
            if matching:
                registry['plugins'][registry['plugins'].index(matching[0])] = item['previous_entry']
            else:
                registry['plugins'].append(item['previous_entry'])
        elif matching:
            registry['plugins'].remove(matching[0])
    empty_default = {'name': 'personal', 'interface': {'displayName': 'Personal'}, 'plugins': []}
    if not saved['marketplace_existed'] and registry == empty_default:
        marketplace.unlink()
    else:
        atomic_json(marketplace, registry)


def rollback_packages(plan, report_dir, report, *, trust=True):
    """Restore own immutable package/cache through the official plugin CLI."""
    saved = report.get('packages_before')
    if saved is None:
        return
    from app_server_bridge import resolve_codex_cli
    attempted = set(report.get('plugin_add_attempted', []))
    directory = report_dir / 'package-rollback'
    directory.mkdir(mode=0o700, exist_ok=True)
    result = {'ok': False, 'restored': [], 'removed': []}
    report['package_rollback'] = result
    for item in saved['packages']:
        previous = item['previous_package']
        if previous:
            _verify_tree(Path(previous['snapshot']), previous['files'])
        _rollback_registration(item)
        if item['name'] not in attempted:
            continue
        cli = resolve_codex_cli()
        if previous:
            add_plugin(cli, previous, directory)
            _verify_tree(Path(previous['installed_root']), previous['files'])
            old_plan = dict(plan, packages=[previous])
            if trust:
                config_write(plan['home'], enable_edits({previous['plugin_id']: True}))
                result['hooks'] = trust_reviewed_hooks(old_plan)
            else:
                config_write(plan['home'], enable_edits({previous['plugin_id']: False}))
            result['restored'].append(previous['plugin_id'])
        else:
            removal = subprocess.run([str(cli), 'plugin', 'remove', item['name'] + '@personal', '--json'],
                capture_output=True, text=True, timeout=60,
                env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
            atomic_json(directory / (item['name'] + '-remove.json'),
                {'returncode': removal.returncode, 'stdout': removal.stdout, 'stderr': removal.stderr})
            if removal.returncode:
                raise InstallError('Official removal of the failed fresh package was not confirmed')
            result['removed'].append(item['name'] + '@personal')
    _rollback_marketplace(plan, saved)
    result['ok'] = True


def rpc(method, params):
    from app_server_bridge import query_app_server
    result = query_app_server([(method, params)], experimental=True)[0]
    if not isinstance(result, dict) or "error" in result:
        raise InstallError("Codex RPC failed: " + method + "; " + str(result.get("error", "invalid response"))[:300])
    return result


def config_state(home):
    result = rpc("config/read", {"includeLayers": True})
    path = str(Path(home) / ".codex/config.toml")
    layer = next((item for item in result.get("layers") or [] if item.get("name", {}).get("type") == "user"
                  and Path(item["name"].get("file", "")).resolve() == Path(path).resolve()), None)
    if not layer or not isinstance(layer.get("version"), str):
        raise InstallError("Codex did not return the expected user config version")
    return {"file": path, "version": layer["version"], "plugins": result.get("config", {}).get("plugins", {})}


def config_write(home, edits, expected=None):
    state = expected or config_state(home)
    result = rpc("config/batchWrite", {"edits": edits, "filePath": state["file"],
                 "expectedVersion": state["version"], "reloadUserConfig": True})
    if result.get("status") != "ok":
        raise InstallError("Codex config update was overridden or not confirmed")
    return result


def enable_edits(values):
    return [{"keyPath": "plugins." + json.dumps(key) + ".enabled", "value": bool(value), "mergeStrategy": "upsert"}
            for key, value in values.items()]


def add_plugin(cli, package, report_dir):
    result = subprocess.run([str(cli), "plugin", "add", package["plugin_id"], "--json"],
                            capture_output=True, text=True, timeout=60,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    atomic_json(report_dir / (package["name"] + "-install.json"),
                {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr})
    if result.returncode:
        raise InstallError("Official plugin add failed for " + package["name"] + "; see the private install report")


def _expected_hooks(package):
    root = Path(package["installed_root"]).resolve()
    config = json.loads((root / "hooks/hooks.json").read_text())
    result = {}
    for event, groups in config["hooks"].items():
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
        for group_index, group in enumerate(groups):
            for handler_index, handler in enumerate(group["hooks"]):
                if handler.get("type") != "command" or not isinstance(handler.get("command"), str):
                    raise InstallError("Only reviewed command Hook handlers can be trusted by this installer")
                key = package["plugin_id"] + ":hooks/hooks.json:" + snake + ":" + str(group_index) + ":" + str(handler_index)
                result[key] = {"command": handler["command"].replace("${PLUGIN_ROOT}", str(root)),
                               "source_path": str(root / "hooks/hooks.json"), "package": package}
    if not result:
        raise InstallError("Plugin has no reviewed Hooks: " + package["name"])
    return result


def reviewed_hooks(plan):
    expected = {}
    for package in plan["packages"]:
        _verify_tree(Path(package["installed_root"]), package["files"])
        expected.update(_expected_hooks(package))
    response = rpc("hooks/list", {"cwds": [plan["project_root"]], "forceReload": True})
    actual = {}
    for group in response.get("data", []):
        if group.get("errors"):
            raise InstallError("Codex reported Hook discovery errors")
        for hook in group.get("hooks", []):
            if hook.get("pluginId") not in {package["plugin_id"] for package in plan["packages"]}:
                continue
            key = hook.get("key")
            if key not in expected or key in actual:
                raise InstallError("Unexpected or duplicate split-plugin Hook")
            wanted = expected[key]
            if (hook.get("source") != "plugin" or hook.get("handlerType") != "command"
                    or Path(hook.get("sourcePath", "")).resolve() != Path(wanted["source_path"])
                    or shlex.split(hook.get("command", "")) != shlex.split(wanted["command"])
                    or hook.get("enabled") is not True or not HASH_RE.fullmatch(hook.get("currentHash", ""))):
                raise InstallError("Hook does not match the reviewed installed package: " + str(key))
            actual[key] = hook
    if set(actual) != set(expected):
        raise InstallError("Some reviewed plugin Hooks were not discovered")
    return actual


def trust_reviewed_hooks(plan):
    before = reviewed_hooks(plan)
    edits = [{"keyPath": "hooks.state." + json.dumps(key) + ".trusted_hash", "value": hook["currentHash"],
              "mergeStrategy": "upsert"} for key, hook in before.items() if hook.get("trustStatus") != "trusted"]
    if edits:
        config_write(plan["home"], edits)
    after = reviewed_hooks(plan)
    if any(hook.get("trustStatus") != "trusted" or hook.get("currentHash") != before[key]["currentHash"]
           for key, hook in after.items()):
        raise InstallError("Reviewed Hook trust did not stabilize; no additional Hooks were approved")
    return [{"key": key, "trust": hook["trustStatus"], "current_hash": hook["currentHash"]}
            for key, hook in after.items()]


def _plist_owned(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise InstallError("Board LaunchAgent ownership or permissions are unsafe")
    with path.open("rb") as source:
        value = plistlib.load(source)
    args = value.get("ProgramArguments")
    if not isinstance(args, list) or len(args) != 2 or not all(isinstance(arg, str) for arg in args):
        raise InstallError("Board LaunchAgent must use the existing two-argument Python entry")
    root = Path(args[1]).resolve().parents[1]
    control._validate_plist(path, root)
    control._root(root)
    return value, root


def _assert_managed_listener(root, data, deadline):
    listener = control._verified_listener(root, deadline)
    job = control._launch_info(deadline)
    if listener:
        if not job or job.get("pid") != listener["pid"]:
            raise InstallError("Board listener is not owned by the expected LaunchAgent; refusing replacement")
        control._stop_health(listener, root, data, deadline, False, None)
    elif job:
        # A crash loop can have a launchd PID before opening its TCP socket.
        # Authorize replacement by the owned plist and exact process identity;
        # never manufacture a healthy response for a failed service.
        _, owned_root = _plist_owned(control._plist_path())
        if owned_root != Path(root).resolve():
            raise InstallError('Loaded service plist no longer matches the expected runtime root')
        if job.get('pid'):
            identity = control._process_identity(job['pid'], deadline)
            if identity is None:
                try:
                    os.kill(job['pid'], 0)  # Existence probe only; never terminate a PID.
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    raise InstallError('Cannot prove that the failed service PID exited') from exc
                else:
                    raise InstallError('Failed service PID is live but its identity is unverifiable')
            if identity and (identity['uid'] != os.getuid()
                             or not control._python_server_command(identity['command'], Path(root).resolve())):
                raise InstallError('Failed service PID belongs to an unverified process; refusing replacement')
        # An exited PID is safe to unload only through this validated job label.
        # The caller uses launchctl bootout, not a signal to the stale PID.
    return listener, job


def migrate_service(plan, report_dir, timeout=45, locked=False):
    """Retarget only a verified idle managed job; never signal a listener PID."""
    data, new_root = Path(plan["data_dir"]), Path(plan["release_root"])
    deadline = time.monotonic() + timeout
    with (nullcontext() if locked else control.startup_lock(data, min(2, control._remaining(deadline)))):
        control._assert_idle(data)
        plist = control._plist_path()
        if not plist.exists():
            if control._listener_pids(deadline):
                raise InstallError('New board port is already in use')
            value = {'Label': control.LABEL, 'ProgramArguments': [sys.executable, str(new_root/'scripts/server.py')],
                     'WorkingDirectory': str(new_root), 'RunAtLoad': True, 'KeepAlive': True,
                     'ThrottleInterval': 5, 'EnvironmentVariables': {'PATH': os.environ.get('PATH','/usr/bin:/bin'),
                         'BOARD_DATA_DIR': str(data), 'PLUGIN_DATA': str(data), 'PYTHONDONTWRITEBYTECODE': '1'},
                     'StandardOutPath': str(data/'server.log'), 'StandardErrorPath': str(data/'server.log')}
            atomic_bytes(plist, plistlib.dumps(value), 0o600)
            try:
                control._launch(['launchctl','bootstrap',control._domain(),str(plist)],deadline)
                ready=control._wait_ready(new_root,plan['runtime_version'],deadline,True,data_dir=data)
                return {'changed': True, 'fresh_install': True, 'previous_root': None, **ready}
            except Exception:
                cleanup_deadline=time.monotonic()+15
                if control._launch_info(cleanup_deadline):
                    control._launch(['launchctl','bootout',control._job()],cleanup_deadline)
                plist.unlink(missing_ok=True)
                raise
        original_bytes = plist.read_bytes()
        value, old_root = _plist_owned(plist)
        listener, job = _assert_managed_listener(old_root, data, deadline)
        atomic_bytes(report_dir / "LaunchAgent-before.plist", original_bytes)
        if old_root == new_root:
            ready = control._ready(new_root, plan["runtime_version"], deadline, True, data)
            if ready:
                return {"changed": False, "previous_root": str(old_root), **ready}
        changed = False
        try:
            control._assert_idle(data)
            if job:
                control._launch(["launchctl", "bootout", control._job()], deadline)
                changed = True
            while control._listener_pids(deadline) or (job and control._launch_info(deadline) is not None):
                # A delayed or foreign listener is never killed by the installer.
                # launchd may retain the old label after its TCP socket closes;
                # bootstrapping before that unregister finishes can return EIO.
                control._remaining(deadline)
                time.sleep(0.1)
            control._assert_idle(data)
            value["ProgramArguments"] = [value["ProgramArguments"][0], str(new_root / "scripts/server.py")]
            value["WorkingDirectory"] = str(new_root)
            env = value.setdefault("EnvironmentVariables", {})
            env.update({"PLUGIN_DATA": str(data), "BOARD_DATA_DIR": str(data), "PYTHONDONTWRITEBYTECODE": "1"})
            atomic_bytes(plist, plistlib.dumps(value), 0o600)
            changed = True
            control._launch(["launchctl", "bootstrap", control._domain(), str(plist)], deadline)
            ready = control._wait_ready(new_root, plan["runtime_version"], deadline, True, data_dir=data)
            return {"changed": True, "previous_root": str(old_root), **ready}
        except Exception as exc:
            if changed:
                try:
                    rollback_deadline = time.monotonic() + 15
                    control._assert_idle(data)
                    new_job = control._launch_info(rollback_deadline)
                    pids = control._listener_pids(rollback_deadline)
                    if new_job and new_job.get("pid"):
                        identity = control._process_identity(new_job["pid"], rollback_deadline)
                        if (not identity or identity["uid"] != os.getuid()
                                or not control._python_server_command(identity["command"], new_root)):
                            raise InstallError("Rollback found a different managed process")
                        control._launch(["launchctl", "bootout", control._job()], rollback_deadline)
                    elif pids:
                        raise InstallError("Rollback will not stop an unmanaged listener")
                    while control._listener_pids(rollback_deadline):
                        control._remaining(rollback_deadline)
                        time.sleep(0.1)
                    atomic_bytes(plist, original_bytes, 0o600)
                    if job:
                        control._launch(["launchctl", "bootstrap", control._domain(), str(plist)], rollback_deadline)
                    atomic_json(report_dir / "service-rollback.json", {"ok": True, "previous_root": str(old_root)})
                except Exception as rollback_error:
                    atomic_json(report_dir / "service-rollback.json", {"ok": False, "error": str(rollback_error)[:500]})
            raise InstallError("Shared board migration failed: " + str(exc)) from exc


def _apply_locked(plan, report_dir, report, timeout):
    from app_server_bridge import resolve_codex_cli
    data = Path(plan["data_dir"])
    control._assert_idle(data)
    if control._plist_path().is_file():
        value, root = _plist_owned(control._plist_path())
        _assert_managed_listener(root, data, time.monotonic() + 8)
    stage_tree(Path(plan["project_root"]), Path(plan["release_root"]), plan["files"])
    if build_version(Path(plan["release_root"])) != plan["runtime_version"]:
        raise InstallError("Shared runtime version changed while staging")
    for package in plan["packages"]:
        stage_tree(Path(package["source"]), Path(package["snapshot"]), package["files"])
    if not plan["packages"]:
        # Runtime and service only (e.g. Claude-only hosts): Codex config is untouched.
        report["service"] = migrate_service(plan, report_dir, timeout, locked=True)
        import tunnel_control
        report["tunnel"] = {"attempted": True}  # roll back a part-way tunnel change too
        report["tunnel"] = tunnel_control.install(plan["release_root"], plan["data_dir"], report_dir)
        write_runtime_locator(
            data,
            plan["release_root"],
            plan["runtime_version"],
            plan["release_hash"],
            python=plan.get("python") or sys.executable,
            installed_by=plan.get("installed_by"),
            app_mode=bool(plan.get("app_mode")),
            locator=plan["locator"],
            report_dir=report_dir,
        )
        (data/'service-disabled.json').unlink(missing_ok=True)
        report["ok"] = True
        return
    report["packages_before"] = snapshot_packages(plan, report_dir)
    report["registrations"] = register_packages(plan, report_dir)
    _backup(Path(plan["home"]) / ".codex/config.toml", report_dir, "config-before.toml")
    state = config_state(plan["home"])
    ids = [OLD_PLUGIN] + [item["plugin_id"] for item in plan["packages"]]
    prior_enabled = {key: bool(state["plugins"].get(key, {}).get("enabled", False)) for key in ids}
    report["previous_plugin_selection"] = prior_enabled
    report["previous_plugin_presence"] = {key: key in state["plugins"] for key in ids}
    # Official add may enable its new package, so disable the old one first.
    config_write(plan["home"], enable_edits({key: False for key in ids}), expected=state)
    report["plugin_selection_changed"] = True
    cli = resolve_codex_cli()
    report["plugin_add_attempted"] = []
    for package in plan["packages"]:
        report["plugin_add_attempted"].append(package["name"])
        add_plugin(cli, package, report_dir)
    report["service"] = migrate_service(plan, report_dir, timeout, locked=True)
    import tunnel_control
    report["tunnel"] = {"attempted": True}  # roll back a part-way tunnel change too
    report["tunnel"] = tunnel_control.install(plan["release_root"], plan["data_dir"], report_dir)
    write_runtime_locator(
        data,
        plan["release_root"],
        plan["runtime_version"],
        plan["release_hash"],
        python=plan.get("python") or sys.executable,
        installed_by=plan.get("installed_by"),
        app_mode=bool(plan.get("app_mode")),
        locator=plan["locator"],
        report_dir=report_dir,
    )
    config_write(plan["home"], enable_edits({OLD_PLUGIN: False, **{item["plugin_id"]: True for item in plan["packages"]}}))
    report["hooks"] = trust_reviewed_hooks(plan)
    final = config_state(plan["home"])["plugins"]
    if any(final.get(item["plugin_id"], {}).get("enabled") is not True for item in plan["packages"]):
        raise InstallError("Split plugin selection did not persist")
    (data/'service-disabled.json').unlink(missing_ok=True)
    report["ok"] = True


def _restore_interpreter(interp_path, saved_interp, saved_locator=None, *, unlink_when_absent=False):
    if saved_interp.is_file():
        atomic_bytes(interp_path, saved_interp.read_bytes())
        return
    if saved_locator is not None and saved_locator.is_file():
        try:
            prev_py = json.loads(saved_locator.read_text()).get("python")
        except (OSError, ValueError):
            prev_py = None
        if isinstance(prev_py, str) and prev_py and "\n" not in prev_py and "\r" not in prev_py:
            atomic_bytes(interp_path, (prev_py + "\n").encode("utf-8"))
            return
    if unlink_when_absent:
        interp_path.unlink(missing_ok=True)


def rollback_runtime(plan, report_dir, report, timeout):
    """Undo a completed retarget if a later install/trust gate fails."""
    service = report.get("service")
    if not service or not service.get("changed"):
        return
    locator=Path(plan['locator'])
    interp=interpreter_path(plan['data_dir'])
    saved_locator=report_dir/'runtime-location-before.json'
    saved_interp=report_dir/'interpreter-before'
    if saved_locator.is_file():
        atomic_bytes(locator,saved_locator.read_bytes())
        _restore_interpreter(interp, saved_interp, saved_locator, unlink_when_absent=True)
    elif service.get('fresh_install'):
        locator.unlink(missing_ok=True)
        _restore_interpreter(interp, saved_interp, unlink_when_absent=True)
    elif saved_interp.is_file():
        atomic_bytes(interp, saved_interp.read_bytes())
    if report.get('tunnel'):
        import tunnel_control
        tunnel_control.restore(report_dir,plan['data_dir'])
    if service.get("fresh_install"):
        deadline=time.monotonic()+timeout
        if control._launch_info(deadline): control._launch(["launchctl","bootout",control._job()],deadline)
        control._plist_path().unlink(missing_ok=True)
        report["runtime_rollback"]={"ok": True,"fresh_install_removed":True}
        return
    previous_root = Path(service["previous_root"]).resolve()
    rollback = dict(plan, release_root=str(previous_root), runtime_version=build_version(previous_root))
    directory = report_dir / "runtime-rollback"
    directory.mkdir(mode=0o700, exist_ok=True)
    migrate_service(rollback, directory, timeout)
    locator = Path(plan["locator"])
    current = json.loads(locator.read_text()) if locator.exists() else None
    if current and current.get("root") == str(previous_root):
        report["runtime_rollback"] = {"ok": True, "root": str(previous_root)}
        return
    if current and current.get("root") != plan["release_root"]:
        raise InstallError("Runtime locator changed during rollback; refusing to overwrite it")
    backup = report_dir / "runtime-location-before.json"
    if backup.is_file():
        previous = json.loads(backup.read_text())
        if previous.get("root") != str(previous_root):
            raise InstallError("Saved runtime locator does not match the previous service root")
        atomic_bytes(locator, backup.read_bytes())
        _restore_interpreter(interp, saved_interp, backup, unlink_when_absent=True)
    elif locator.exists():
        # The legacy plugin did not use a runtime locator.
        locator.unlink()
        _restore_interpreter(interp, saved_interp, unlink_when_absent=True)
    report["runtime_rollback"] = {"ok": True, "root": str(previous_root)}


def apply_plan(plan, timeout=45):
    report_dir = Path(plan["data_dir"]) / "install-reports" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])
    report_dir.mkdir(mode=0o700, parents=True)
    report = {"schema": 1, "ok": False, "plan": plan, "app_restart_required": bool(plan["packages"])}
    atomic_json(report_dir / "report.json", report)
    try:
        # Hold the same admission lock through the whole migration, so a new
        # workflow event cannot enter between the idle check and replacement.
        with control.startup_lock(Path(plan["data_dir"]), 2):
            _apply_locked(plan, report_dir, report, timeout)
        return report_dir, report
    except Exception as exc:
        report["error"] = str(exc)[:1000]
        exc.install_report = str(report_dir / "report.json")
        runtime_rollback_ok = True
        try:
            rollback_runtime(plan, report_dir, report, timeout)
        except Exception as rollback_error:
            runtime_rollback_ok = False
            report["runtime_rollback"] = {"ok": False, "error": str(rollback_error)[:500]}
        package_rollback_ok = True
        try:
            rollback_packages(plan, report_dir, report, trust=runtime_rollback_ok)
        except Exception as rollback_error:
            package_rollback_ok = False
            report['package_rollback'] = {'ok': False, 'error': str(rollback_error)[:500]}
        prior_enabled = report.get("previous_plugin_selection")
        if prior_enabled is not None and report.get("plugin_selection_changed"):
            try:
                # The preflight rejected mixed old/new selections. Restore an
                # existing split installation too, not just first migration.
                restored = runtime_rollback_ok and package_rollback_ok
                presence = report.get('previous_plugin_presence', {})
                selection = ({key: value for key, value in prior_enabled.items() if presence.get(key, True)}
                             if restored else {key: False for key in prior_enabled})
                if selection:
                    config_write(plan["home"], enable_edits(selection))
                report["plugin_selection_rollback"] = ("previous non-overlapping selection restored" if restored
                    else "own feature plugin disabled because runtime/package rollback could not be verified")
            except Exception as rollback_error:
                report["plugin_selection_rollback"] = "failed: " + str(rollback_error)[:300]
        raise
    finally:
        atomic_json(report_dir / "report.json", report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", "--dry-run", action="store_true", help="Read-only plan (the default)")
    mode.add_argument("--apply", action="store_true", help="Apply the reviewed local migration")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".codex/session-board-ui")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--no-codex-plugin", action="store_true",
                        help="Install the shared runtime and service only; leave Codex config untouched")
    args = parser.parse_args(argv)
    if not 5 <= args.timeout <= 300:
        parser.error("--timeout must be between 5 and 300 seconds")
    try:
        plan = make_plan(args.project_root, args.data_dir, args.home, codex=not args.no_codex_plugin)
        if not args.apply:
            print(json.dumps({"ok": True, "mode": "plan", "plan": plan}, ensure_ascii=False, indent=2))
            return 0
        if args.home.resolve() != Path.home().resolve() or args.data_dir.resolve() != (Path.home() / ".codex/session-board-ui").resolve():
            raise InstallError("--apply is restricted to this user's existing board home/data directory")
        report_dir, report = apply_plan(plan, args.timeout)
        print(json.dumps({"ok": report["ok"], "mode": "apply", "report": str(report_dir / "report.json"),
                          "app_restart_required": report["app_restart_required"]}, ensure_ascii=False))
        return 0
    except (InstallError, control.ServiceControlError, OSError, ValueError, subprocess.SubprocessError) as exc:
        failure = {"ok": False, "error": str(exc)[:1000]}
        if getattr(exc, "install_report", None):
            failure["report"] = exc.install_report
        print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
