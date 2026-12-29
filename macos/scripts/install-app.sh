#!/usr/bin/env bash
set -euo pipefail

# Keep the transaction in a single process so flock and rollback share its lifetime.
export PYTHONDONTWRITEBYTECODE=1
exec python3 -B -u - "${BASH_SOURCE[0]}" "$@" <<'PY'
import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import sqlite3

_wall_time = time.time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SCRIPT = Path(sys.argv[1]).resolve()
ROOT = SCRIPT.parents[2]
sys.path.insert(0, str(ROOT))

from tatai.install import guards, rename_switch
from service_control import _python_server_command

PROFILES = {
    'tower': rename_switch.TOWER_TARGET_IDENTITY,
    'tatai': rename_switch.TATAI_TARGET_IDENTITY,
    'legacy': rename_switch.LEGACY_IDENTITY,
}
PAYLOAD = Path('Contents/Resources/payload')
HOME_PAGE = 'assets/dashboard.html'
PENDING_INSTALL_STATE_FILE = 'pending-local-install.json'
LOCAL_INSTALL_RECEIPT_FILE = 'local-install-receipt.json'
LAUNCH_READY_TIMEOUT_SECONDS = 150
VERIFY_FILES = (
    HOME_PAGE,
    'tatai/core/team_orchestrator.py',
    'tatai/hosts/antigravity/watch.py',
    'tatai/install/guards.py',
    'tatai/web/handlers/antigravity.py',
)


def safe_print(*args, file=None, **kwargs):
    try:
        print(*args, file=sys.stdout if file is None else file, **kwargs)
    except BrokenPipeError:
        pass


def served_home_page_hashes(payload):
    """SHA256 values the running board may serve for `/`, mirroring tatai/web/static.py.

    The local page is dashboard.html with a `board-visual-sandbox` meta tag naming the hashed
    sandbox file inserted before <title>; the plain file stays accepted for builds without it.
    """
    page = (payload / HOME_PAGE).read_text(encoding='utf-8')
    hashes = {hashlib.sha256(page.encode('utf-8')).hexdigest()}
    sandbox = payload / 'assets/visual-sandbox.html'
    if sandbox.is_file():
        name = f"visual-sandbox-{hashlib.sha256(sandbox.read_bytes()).hexdigest()[:16]}.html"
        local_page = page.replace('<title>', f'<meta name="board-visual-sandbox" content="/{name}">\n<title>', 1)
        hashes.add(hashlib.sha256(local_page.encode('utf-8')).hexdigest())
    return hashes


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


LOOPBACK = build_opener(ProxyHandler({}), NoRedirect())


class InstallError(RuntimeError):
    pass


class GuardBlocked(InstallError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def parse_args():
    parser = argparse.ArgumentParser(prog=SCRIPT.name, description='验证、替换并重启 Tower macOS 客户端。')
    parser.add_argument('--source', type=Path, help='源 App，默认 dist/Tower.app')
    parser.add_argument('--target', type=Path, help='目标 App，默认 /Applications/Tower.app')
    parser.add_argument('--profile', choices=PROFILES, default='tower')
    parser.add_argument('--build', action='store_true', help='先构建并保留签名的 App（自动选用本机开发者证书，无证书时 ad-hoc）')
    parser.add_argument('--data-dir', type=Path, help='客户端数据目录')
    parser.add_argument('--extra-data-dir', type=Path, action='append', default=[], help='额外守卫目录，可重复')
    parser.add_argument('--data-dir-only', action='store_true', help='隔离测试仅检查显式指定的数据目录')
    parser.add_argument('--port', type=int, help='本地端口，默认读取运行配置或使用 50544')
    parser.add_argument('--force', action='store_true', help='兼容参数：默认即强制覆盖安装')
    parser.add_argument('--guard', action='store_true', help='显式开启活跃协同会话阻塞守卫')
    parser.add_argument('--wait-idle', nargs='?', const=180, type=int, metavar='SECONDS', help='每 2 秒检查空闲，默认等 180 秒')
    parser.add_argument('--detach', action='store_true', help='在独立后台会话执行，需指定 --log')
    parser.add_argument('--log', type=Path, help='追加保存后台执行日志')
    parser.add_argument('--dry-run', action='store_true', help='只校验源包、守卫并打印计划')
    parser.add_argument('--skip-codesign', action='store_true', help='隔离测试跳过严格验签')
    parser.add_argument('--skip-relaunch', action='store_true', help='隔离测试跳过拉起')
    parser.add_argument('--skip-http-verify', action='store_true', help='隔离测试跳过 HTTP 及运行态哈希验收')
    parser.add_argument('--launch-cmd', help='隔离测试用 shell 命令代替 open')
    args = parser.parse_args(sys.argv[2:])
    if args.detach and (args.log is None or args.dry_run):
        parser.error('--detach 需要 --log，且不能与 --dry-run 同用')
    if args.wait_idle is not None and args.wait_idle < 0:
        parser.error('--wait-idle 等待秒数须为非负整数')
    if args.force and (args.guard or args.wait_idle is not None):
        parser.error('--force 与 --guard / --wait-idle 互斥')
    if args.guard and args.wait_idle is not None:
        parser.error('--guard 与 --wait-idle 互斥')
    if args.data_dir_only and args.data_dir is None:
        parser.error('--data-dir-only 需要 --data-dir')
    return args


def bundle_path(path):
    path = path.expanduser().absolute()
    if path.suffix != '.app' or path.is_symlink():
        raise InstallError(f'App 路径须为非符号链接的 .app 目录：{path}')
    return path.resolve()


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise InstallError(f'JSON 须为对象：{path}')
    return value


def _bundle_version(bundle):
    try:
        with (Path(bundle) / 'Contents/Info.plist').open('rb') as stream:
            info = plistlib.load(stream)
        value = info.get('CFBundleShortVersionString')
        return value.strip() if isinstance(value, str) else (str(value) if value is not None else '')
    except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
        return ''


def _read_install_state(data_dir):
    try:
        value = json.loads((Path(data_dir) / PENDING_INSTALL_STATE_FILE).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def write_install_state(data_dir, payload):
    try:
        directory = Path(data_dir)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / PENDING_INSTALL_STATE_FILE
        tmp = directory / f'.{PENDING_INSTALL_STATE_FILE}.{os.getpid()}.tmp'
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        os.replace(tmp, target)
    except OSError:
        pass


def write_local_install_receipt(data_dir, payload):
    try:
        directory = Path(data_dir)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / LOCAL_INSTALL_RECEIPT_FILE
        tmp = directory / f'.{LOCAL_INSTALL_RECEIPT_FILE}.{os.getpid()}.tmp'
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        os.replace(tmp, target)
    except OSError:
        pass


def bundle_executable(bundle, identity):
    with (bundle / 'Contents/Info.plist').open('rb') as stream:
        info = plistlib.load(stream)
    if info.get('CFBundleIdentifier') != identity['BUNDLE_IDENTIFIER']:
        raise InstallError(f'App 标识须为 {identity["BUNDLE_IDENTIFIER"]}：{bundle}')
    name = info.get('CFBundleExecutable')
    if not isinstance(name, str) or not name or Path(name).name != name or name in {'.', '..'}:
        raise InstallError(f'CFBundleExecutable 无效：{bundle}')
    executable = bundle / 'Contents/MacOS' / name
    if executable.resolve() != executable or not executable.is_file() or not os.access(executable, os.X_OK):
        raise InstallError(f'App 可执行文件缺失或无效：{executable}')
    return executable


def file_hash(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def pyc_inventory(bundle):
    return {str(path.relative_to(bundle)): file_hash(path) for path in bundle.rglob('*.pyc') if path.is_file()}


@contextmanager
def file_lock(path, *, create=False):
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except FileNotFoundError:
        if create:
            raise
        yield True
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InstallError(f'锁文件须为普通文件：{path}')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def clear_tree(path):
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise InstallError(f'暂存或备份路径须为非符号链接的目录：{path}')
    if path.exists():
        shutil.rmtree(path)


def lock_pid(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise InstallError(f'锁文件须为普通文件：{path}')
        try:
            return int(stream.read(64))
        except ValueError:
            return None


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    state: str
    started: str
    command: str

    def alive(self):
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        return True


def processes(pid=None):
    selection = ['-p', str(pid)] if pid is not None else ['-ax']
    result = subprocess.run(
        ['ps', *selection, '-ww', '-o', 'pid=,ppid=,uid=,state=,lstart=,command='],
        text=True, capture_output=True, timeout=2, env={**os.environ, 'LC_ALL': 'C'},
    )
    if result.returncode and not (pid is not None and result.returncode == 1 and not result.stderr):
        raise InstallError(f'读取进程表失败：{result.stderr.strip()}')
    table = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 9)
        if len(fields) >= 9 and int(fields[2]) == os.getuid():
            number = int(fields[0])
            table[number] = Process(number, int(fields[1]), fields[3], ' '.join(fields[4:9]),
                                    fields[9] if len(fields) == 10 else '')
    return table


if sys.platform == 'darwin':
    proc_pidpath = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath
    proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    proc_pidpath.restype = ctypes.c_int


def executable_path(pid):
    if sys.platform == 'darwin':
        buffer = ctypes.create_string_buffer(4096)
        if proc_pidpath(pid, buffer, len(buffer)) > 0:
            return Path(os.fsdecode(buffer.value))
        return None
    try:
        return Path(os.readlink(f'/proc/{pid}/exe'))
    except OSError:
        return None


def same_process(previous, observed):
    return (observed is not None and not observed.state.startswith('Z')
            and previous.started == observed.started and observed.alive())


def send_signal(process, signum, executable):
    observed = processes(process.pid).get(process.pid)
    if not same_process(process, observed):
        return
    if executable_path(process.pid) != executable:
        return
    try:
        os.kill(process.pid, signum)
        safe_print(f'PROCESS_SIGNAL={signum.name} pid={process.pid}')
    except ProcessLookupError:
        pass


class Installer:
    def __init__(self, args):
        self.args = args
        self.identity = PROFILES[args.profile]
        app_name = self.identity['BUNDLE_NAME'] + '.app'
        self.source = bundle_path(args.source or ROOT / 'dist' / app_name)
        self.target = bundle_path(args.target or Path('/Applications') / app_name)
        self.staging = self.target.with_name(f'.{self.target.name}.staging')
        self.backup = self.target.with_name(f'.{self.target.name}.prev')
        self.install_lock = self.target.with_name(f'.{self.target.name}.install.lock')
        if self.target == Path('/Applications/Tower.app') and (
            args.profile != 'tower' or args.data_dir_only or args.skip_codesign or args.skip_relaunch
            or args.skip_http_verify or args.launch_cmd
        ):
            raise InstallError('/Applications/Tower.app 须使用 tower 标识及完整安装验证')
        for path in (self.target, self.staging, self.backup, self.install_lock):
            if path == self.source or path in self.source.parents or self.source in path.parents:
                raise InstallError('源包、目标包和事务路径须彼此独立')
        defaults = guards.default_tower_data_dirs(profile=args.profile)
        data_dir = args.data_dir if args.data_dir is not None else os.environ.get(self.identity['ENV_DATA_DIR'])
        self.data = Path(data_dir).expanduser().resolve() if data_dir else defaults[0]
        self.guard_dirs = [self.data, *args.extra_data_dir]
        if not args.data_dir_only:
            self.guard_dirs.extend(defaults)
        self.instance_lock = self.data / 'menubar.lock'
        self.locator = self.data / 'runtime-location.json'
        self.releases = self.data / 'runtime/releases'
        port = args.port
        if port is None:
            port = os.environ.get(self.identity['ENV_PORT']) or read_json(self.locator).get('port')
        if port is None:
            port = self.identity['DEFAULT_PORT']
        if not re.fullmatch(r'[0-9]+', str(port)) or not 1024 <= int(port) <= 65535:
            raise InstallError(f'端口须在 1024–65535 之间：{port}')
        self.url = f'http://127.0.0.1:{port}'
        self.port = str(port)
        self.started_at = _wall_time()
        self.forced = not args.guard and args.wait_idle is None
        self.critical = False
        self.deferred_signals = []
        self.launch_pids = {'app_pid': None, 'backend_pid': None}

    def update_local_install_receipt(self, status, *, error=None):
        if self.args.dry_run or self.args.detach:
            return
        now = _wall_time()
        version = (_bundle_version(self.target) or _bundle_version(self.source)) if status == 'ok' else _bundle_version(self.source)
        write_local_install_receipt(self.data, {
            'status': status,
            'phase': {'installing': 'stop', 'ok': 'done', 'blocked': 'blocked', 'failed': 'failed'}[status],
            'pid': os.getpid(),
            'log': str(self.args.log.expanduser().resolve()) if self.args.log else None,
            'repo_root': str(ROOT),
            'target': str(self.target),
            'source': str(self.source),
            'version': version,
            'deferred': bool(self.args.wait_idle is not None),
            'forced': self.forced,
            **(self.launch_pids if status == 'ok' else {}),
            'started_at': self.started_at,
            'updated_at': now,
            'completed_at': None if status == 'installing' else now,
            'error': error,
        })

    def should_write_install_state(self):
        if self.args.wait_idle is not None:
            return True
        existing = _read_install_state(self.data)
        if not isinstance(existing, dict):
            return False
        if existing.get('pid') == os.getpid():
            return True
        return existing.get('repo_root') == str(ROOT) and existing.get('status') != 'ok'

    def update_install_state(self, status, *, error=None):
        if self.args.dry_run or not self.should_write_install_state():
            return
        now = _wall_time()
        existing = _read_install_state(self.data) or {}
        started_at = (
            existing['started_at']
            if existing.get('pid') == os.getpid() and existing.get('started_at') is not None
            else self.started_at
        )
        log_path = str(self.args.log.expanduser().resolve()) if self.args.log else existing.get('log')
        version = (_bundle_version(self.target) or _bundle_version(self.source)) if status == 'ok' else _bundle_version(self.source)
        write_install_state(self.data, {
            'status': status,
            'pid': os.getpid(),
            'log': log_path,
            'repo_root': str(ROOT),
            'target': str(self.target),
            'source': str(self.source),
            'version': version,
            'started_at': started_at,
            'updated_at': now,
            'completed_at': now,
            'error': error,
        })

    def codesign(self, bundle):
        if not self.args.skip_codesign:
            subprocess.run(['codesign', '--verify', '--deep', '--strict', str(bundle)], check=True, timeout=120)

    def guard(self, deadline):
        first = True
        read_failures = 0
        max_read_retries = 5
        while True:
            try:
                runs = guards.list_active_team_runs_multi(self.guard_dirs, max_age_seconds=None)
            except (RuntimeError, sqlite3.Error) as exc:
                if self.forced:
                    safe_print(f'TEAM_GUARD=FORCED_READ_SKIPPED error={exc}')
                    return
                if deadline is None or self.args.dry_run:
                    raise
                read_failures += 1
                remaining = deadline - time.monotonic()
                if read_failures > max_read_retries or remaining <= 0:
                    raise
                safe_print(f'TEAM_GUARD=READ_RETRY attempt={read_failures}/{max_read_retries} error={exc}')
                time.sleep(min(2, remaining))
                if time.monotonic() >= deadline:
                    raise
                continue
            read_failures = 0
            if not runs:
                safe_print('TEAM_GUARD=IDLE')
                return
            if first or deadline is None or time.monotonic() >= deadline:
                safe_print(guards.format_active_team_warning(runs))
                for run in runs:
                    safe_print('TEAM_RUNNING ' + json.dumps(run, ensure_ascii=False, sort_keys=True))
                first = False
            if self.forced:
                safe_print('TEAM_GUARD=FORCED')
                return
            if deadline is None or self.args.dry_run:
                raise GuardBlocked(2, '活跃协同会话阻止安装')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GuardBlocked(3, '等待协同会话空闲超时')
            time.sleep(min(2, remaining))

    def health(self):
        try:
            with LOOPBACK.open(self.url + '/health?scope=runtime', timeout=0.5) as response:
                value = json.loads(response.read(65537))
                if response.geturl() == self.url + '/health?scope=runtime' and response.status == 200:
                    return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            pass
        return None

    def owned_runtime(self, value):
        if not isinstance(value, str) or not Path(value).is_absolute():
            return None
        path = Path(value).resolve()
        if path == self.target / PAYLOAD or path.parent == self.releases:
            return path
        return None

    def service_from_health(self, health, table):
        if not health or health.get('service') != self.identity['SERVICE']:
            return None, None
        runtime = health.get('runtime')
        pid = health.get('pid')
        if not isinstance(runtime, dict) or type(pid) is not int or runtime.get('pid', pid) != pid:
            return None, None
        data = runtime.get('data_dir')
        root = self.owned_runtime(runtime.get('root'))
        if not isinstance(data, str) or Path(data).resolve() != self.data or root is None:
            return None, None
        process = table.get(pid)
        if process and process.alive() and _python_server_command(process.command, root):
            executable = executable_path(pid)
            if executable and executable.name.lower().startswith('python'):
                return process, root
        return None, None

    def app_processes(self, table, executable):
        recorded = lock_pid(self.instance_lock)
        candidates = table.values()
        if recorded in table:
            candidates = [table[recorded], *(p for p in candidates if p.pid != recorded)]
        return [p for p in candidates if not p.state.startswith('Z') and
                executable_path(p.pid) == executable and p.alive()]

    def stop(self, app_executable, *, reject_other_service=False):
        known_apps = {}
        known_backends = {}
        known_releases = set()
        try:
            locator_root = self.owned_runtime(read_json(self.locator).get('root'))
        except (InstallError, ValueError):
            if reject_other_service:
                raise
            locator_root = None
        if locator_root and locator_root.parent == self.releases:
            known_releases.add(locator_root)

        def discover(*, check_listener=False):
            table = processes()
            health = self.health()
            app_processes = self.app_processes(table, app_executable)
            known_apps.update((p.pid, p) for p in app_processes)
            backend, root = self.service_from_health(health, table)
            if backend:
                known_backends[backend.pid] = (backend, executable_path(backend.pid))
                if root.parent == self.releases:
                    known_releases.add(root)
            elif health and check_listener:
                raise InstallError(f'端口 {self.port} 的健康响应无法确认归属，停止安装')
            for process in table.values():
                parent = table.get(process.parent)
                app_parent = known_apps.get(process.parent)
                if 'server.py' not in process.command:
                    continue
                roots = known_releases
                if app_parent is not None and same_process(app_parent, parent):
                    roots = {*roots, self.target / PAYLOAD}
                if any(_python_server_command(process.command, root) for root in roots):
                    executable = executable_path(process.pid)
                    if executable and executable.name.lower().startswith('python'):
                        known_backends[process.pid] = (process, executable)
            return table

        discover(check_listener=reject_other_service)
        safe_print(f'OLD_PROCESSES app={sorted(known_apps)} backend={sorted(known_backends)}')
        start = time.monotonic()
        for signum, seconds in ((signal.SIGTERM, 12), (signal.SIGKILL, 3)):
            deadline = (start if signum == signal.SIGTERM else time.monotonic()) + seconds
            sent = set()
            while True:
                table = discover()
                remaining = {}
                for process, executable in [
                    *((p, app_executable) for p in known_apps.values()),
                    *known_backends.values(),
                ]:
                    if same_process(process, table.get(process.pid)):
                        remaining[process.pid] = (process, executable)
                if not remaining:
                    with file_lock(self.instance_lock) as released:
                        if released:
                            return set(known_apps), set(known_backends)
                app_remaining = any(pid in known_apps for pid in remaining)
                for process, executable in remaining.values():
                    key = (process.pid, process.started)
                    if key not in sent and (signum == signal.SIGKILL or process.pid in known_apps or not app_remaining):
                        send_signal(process, signum, executable)
                        sent.add(key)
                delay = deadline - time.monotonic()
                if delay <= 0:
                    break
                time.sleep(min(0.2, delay))
        raise InstallError(f'进程未退出或实例锁未释放：pids={sorted(remaining)} lock={self.instance_lock}')

    def launch_readiness(self, app_executable, prior_pids, expected_manifest):
        table = processes()
        recorded = lock_pid(self.instance_lock)
        app = table.get(recorded)
        if app is None or app.pid in prior_pids[0] or not app.alive():
            return None, f'等待 menubar.lock 记录新 App PID（当前 PID={recorded}）'
        executable = executable_path(app.pid)
        if executable != app_executable:
            return None, f'App PID {app.pid} 的可执行路径不匹配（期望 {app_executable}，实际 {executable}）'
        with file_lock(self.instance_lock) as released:
            if released or lock_pid(self.instance_lock) != app.pid:
                return None, f'等待新 App PID {app.pid} 持有 menubar.lock'
        if self.args.skip_http_verify:
            self.launch_pids = {'app_pid': app.pid, 'backend_pid': None}
            safe_print(f'APP_READY pid={app.pid}')
            return None, None

        health = self.health()
        if health is None:
            return None, '等待健康接口 /health?scope=runtime 返回 HTTP 200 和有效 JSON 对象'
        backend, runtime = self.service_from_health(health, table)
        if backend is None:
            return None, '等待健康响应匹配受管后端进程、服务标识和数据目录'
        if backend.pid in prior_pids[1] or backend.parent != app.pid:
            return None, f'等待新 App PID {app.pid} 的新后端子进程（当前 PID={backend.pid}，父 PID={backend.parent}）'
        expected_hash = expected_manifest.get('content_hash')
        if runtime != self.releases / str(expected_hash):
            return None, f'运行时内容哈希不匹配（期望 {expected_hash}，实际运行时路径 {runtime}）'
        locator_root = self.owned_runtime(read_json(self.locator).get('root'))
        if runtime != locator_root:
            return None, f'运行时定位不匹配（健康响应 {runtime}，定位文件 {locator_root}）'
        expected_version = expected_manifest.get('version')
        runtime_version = health['runtime'].get('version')
        if not expected_version or runtime_version != expected_version:
            return None, f'运行时版本不匹配（期望 {expected_version}，实际 {runtime_version}）'
        self.launch_pids = {'app_pid': app.pid, 'backend_pid': backend.pid}
        safe_print(f'APP_READY pid={app.pid} backend={backend.pid}')
        return runtime, None

    def unpause_service_owner(self):
        path = self.data / 'service-owner.json'
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        if not isinstance(value, dict) or value.get('paused') is not True:
            return
        value['paused'] = False
        tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        try:
            tmp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        safe_print('SERVICE_OWNER_UNPAUSED=1')

    def launch(self, app_executable, prior_pids, *, expected_payload):
        if self.args.skip_relaunch:
            return None
        self.unpause_service_owner()
        self.launch_pids = {'app_pid': None, 'backend_pid': None}
        env = {
            **os.environ, 'TOWER_LOCK_WAIT_SECONDS': '8',
            'TOWER_INSTALL_TARGET': str(self.target), 'TOWER_INSTALL_DATA_DIR': str(self.data),
            'TOWER_INSTALL_PORT': self.port,
        }
        timeout = LAUNCH_READY_TIMEOUT_SECONDS
        deadline = time.monotonic() + timeout
        if self.args.launch_cmd:
            try:
                subprocess.run(['/bin/bash', '-c', self.args.launch_cmd], check=True, timeout=timeout, env=env)
            except subprocess.TimeoutExpired as exc:
                raise InstallError(f'等待新 App 与健康后端超时（{timeout} 秒）：等待启动命令完成') from exc
        else:
            command = [
                'open', '-n', '-a', str(self.target), '--env', 'TOWER_LOCK_WAIT_SECONDS=8',
                '--args', '--data-dir', str(self.data), '--port', self.port,
            ]

            def app_started():
                return any(app.pid not in prior_pids[0]
                           for app in self.app_processes(processes(), app_executable))

            started = False
            for attempt in range(2):
                if attempt:
                    try:
                        subprocess.run([
                            '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister',
                            '-f', str(self.target),
                        ], timeout=5, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except (OSError, subprocess.SubprocessError):
                        pass
                try:
                    subprocess.run(command, check=True,
                                   timeout=min(12, max(0.1, deadline - time.monotonic())), env=env)
                except (OSError, subprocess.SubprocessError) as exc:
                    safe_print(f'APP_LAUNCH_RETRY attempt={attempt + 1} error={exc}')
                grace = min(deadline, time.monotonic() + 12)
                while time.monotonic() < grace:
                    if app_started():
                        started = True
                        break
                    time.sleep(min(0.2, max(0, grace - time.monotonic())))
                if started or app_started():
                    started = True
                    break
            if not started:
                safe_print('APP_LAUNCH_FALLBACK=EXECUTABLE')
                subprocess.Popen(
                    [str(app_executable), '--data-dir', str(self.data), '--port', self.port],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True, env=env,
                )
        expected_manifest = read_json(expected_payload / 'manifest.json') if not self.args.skip_http_verify else {}
        pending = '等待启动命令返回后首次检查就绪状态'
        while time.monotonic() < deadline:
            runtime, pending = self.launch_readiness(app_executable, prior_pids, expected_manifest)
            if pending is None:
                return runtime
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        raise InstallError(f'等待新 App 与健康后端超时（{timeout} 秒）：{pending}')

    def verify_files(self, payload, expected):
        for relative, digest in expected.items():
            if file_hash(payload / relative) != digest:
                raise InstallError(f'SHA256 不一致：{payload / relative}')

    def verify(self, runtime, expected, baseline):
        self.verify_files(self.target / PAYLOAD, expected)
        self.verify_files(ROOT, expected)
        if runtime is not None:
            self.verify_files(runtime, expected)
            token = (self.data / 'token').read_text(encoding='utf-8').strip()
            request = Request(self.url + '/', headers={'X-Board-Token': token})
            try:
                with LOOPBACK.open(request, timeout=3) as response:
                    page_hash = hashlib.sha256(response.read()).hexdigest()
                    served = served_home_page_hashes(self.target / PAYLOAD)
                    if response.geturl() != self.url + '/' or response.status != 200 or page_hash not in served:
                        raise InstallError('运行态 HTTP 首页 SHA256 不一致')
            except HTTPError as exc:
                if exc.code != 401:
                    raise
                safe_print('VERIFIED_HTTP_AUTH_GATED status=401')
        for relative, digest in expected.items():
            safe_print(f'VERIFIED_SHA256 {digest} {relative}')
        if pyc_inventory(self.target) != baseline:
            raise InstallError('目标 App 的 .pyc 清单与源包不一致')
        safe_print(f'VERIFIED_PYC count={len(baseline)}')

    def external_volume_projects(self):
        """One recorded project folder per external volume, found without touching the volumes.

        Detected lexically: a home folder whose path goes through a symlink into `/Volumes/<name>`, or a
        folder recorded directly under `/Volumes/<name>`. Only home-side `lstat`/`readlink` are used, since
        file access on a removable volume can block while a macOS privacy prompt is pending.
        """
        db = self.data / 'board-state.sqlite3'
        if not db.is_file():
            return {}
        try:
            conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=3)
            try:
                no_ckpt = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
                if no_ckpt is not None and hasattr(conn, 'setconfig'):
                    try:
                        conn.setconfig(no_ckpt, True)
                    except sqlite3.Error:
                        pass
                rows = conn.execute(
                    "SELECT cwd, MAX(last_activity_at) AS seen FROM observed_sessions "
                    "WHERE cwd IS NOT NULL AND cwd != '' GROUP BY cwd ORDER BY seen DESC"
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return {}
        home = str(Path.home())
        found = {}
        for (cwd,) in ((row[0],) for row in rows):
            volume = None
            if cwd.startswith('/Volumes/'):
                volume = cwd.split('/')[2]
            elif cwd.startswith(home + '/'):
                current = home
                for part in Path(cwd).relative_to(home).parts:
                    current = os.path.join(current, part)
                    try:
                        if not stat.S_ISLNK(os.lstat(current).st_mode):
                            continue
                        target = os.readlink(current)
                    except OSError:
                        break
                    if target.startswith('/Volumes/'):
                        volume = target.split('/')[2]
                    break
            if volume and volume not in found and cwd.startswith(home + '/'):
                found[volume] = cwd
        return found

    def prime_volume_access(self):
        """Have the new Tower touch projects on external drives now, so any macOS privacy prompt appears at
        install time (and is reported here) instead of silently stalling a later team step."""
        projects = self.external_volume_projects()
        if not projects:
            return
        try:
            token = (self.data / 'token').read_text(encoding='utf-8').strip()
        except OSError:
            return
        for volume, folder in projects.items():
            request = Request(f'{self.url}/api/folders?path={quote(folder)}', headers={'X-Board-Token': token})
            try:
                with LOOPBACK.open(request, timeout=10) as response:
                    response.read()
                safe_print(f'VOLUME_ACCESS_OK volume={volume} path={folder}')
            except HTTPError as exc:
                safe_print(f'VOLUME_ACCESS_SKIPPED volume={volume} status={exc.code}')
            except (URLError, TimeoutError, OSError):
                safe_print(f'VOLUME_ACCESS_PENDING volume={volume} path={folder}')
                safe_print(f'请在系统弹窗中允许 Tower 访问可移除宗卷「{volume}」，或到「系统设置 → 隐私与安全性 → '
                      '文件和文件夹 → Tower」打开「可移除宗卷」；否则使用该盘上项目的任务会一直等待。')

    def rollback(self, old_executable, new_executable, *, swapped, stopped_pids):
        if swapped:
            stopped_pids = self.stop(new_executable)
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(self.instance_lock, create=True) as released:
            if not released:
                raise InstallError('实例锁仍被占用，无法安全回滚')
            if swapped:
                self.target.rename(self.staging)
            if self.backup.exists():
                self.backup.rename(self.target)
        if old_executable:
            self.codesign(self.target)
            self.launch(old_executable, stopped_pids, expected_payload=self.target / PAYLOAD)
        safe_print('INSTALL_STATUS=ROLLED_BACK', file=sys.stderr)

    def replace(self, old_executable, new_executable, staged_pyc, expected):
        # Protection lasts through rollback, cleanup and the final durable receipt.
        self.critical = True
        safe_print('INSTALL_PHASE=stop')
        stopped_pids = self.stop(old_executable or new_executable, reject_other_service=True)
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        confirmed_stopped = False
        try:
            safe_print('INSTALL_PHASE=replace')
            with file_lock(self.instance_lock, create=True) as released:
                if not released or self.app_processes(processes(), old_executable or new_executable):
                    raise InstallError('实例在替换前重新启动，停止安装')
                confirmed_stopped = True
                if self.target.exists():
                    self.target.rename(self.backup)
                self.staging.rename(self.target)
                self.codesign(self.target)
            safe_print('INSTALL_PHASE=launch')
            runtime = self.launch(new_executable, stopped_pids, expected_payload=self.target / PAYLOAD)
            safe_print('INSTALL_PHASE=verify')
            self.verify(runtime, expected, staged_pyc)
        except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
            safe_print(f'INSTALL_FAILURE {exc}', file=sys.stderr)
            swapped = not self.staging.exists() and self.target.exists()
            if swapped or self.backup.exists() or (old_executable and confirmed_stopped):
                try:
                    self.rollback(old_executable, new_executable, swapped=swapped,
                                  stopped_pids=stopped_pids)
                except (InstallError, OSError, ValueError, subprocess.SubprocessError) as rollback_error:
                    raise InstallError(f'INSTALL_STATUS=ROLLBACK_FAILED backup={self.backup}: {rollback_error}') from exc
            raise
        clear_tree(self.backup)

    def run(self):
        safe_print('INSTALL_PHASE=source')
        if self.args.build:
            generated = self.source.parent / (self.identity['BUNDLE_NAME'] + '.app')
            if Path('/Applications') in self.source.parents:
                raise InstallError('--build 的输出目录须位于 /Applications 之外')
            if generated != self.source:
                raise InstallError(f'--build 的 --source 文件名须为 {generated.name}')
            if not self.args.dry_run:
                subprocess.run([
                    str(SCRIPT.with_name('build-release-dmg.sh')), '--output-dir', str(self.source.parent),
                    '--profile', self.args.profile, '--keep-app',
                ], check=True)
            else:
                safe_print(f'INSTALL_PLAN_BUILD profile={self.args.profile} output={self.source.parent}')
        executable = bundle_executable(self.source, self.identity)
        new_executable = self.target / executable.relative_to(self.source)
        self.codesign(self.source)
        old_executable = bundle_executable(self.target, self.identity) if self.target.exists() else None

        safe_print('INSTALL_PHASE=guard')
        deadline = None if self.args.wait_idle is None else time.monotonic() + self.args.wait_idle
        self.guard(deadline)
        if self.args.dry_run:
            safe_print(f'INSTALL_STATUS=DRY_RUN source={self.source} target={self.target} port={self.port}')
            return

        self.target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(self.install_lock, create=True) as acquired:
            if not acquired:
                raise InstallError(f'已有安装正在进行：{self.target}')
            if self.backup.exists() or self.backup.is_symlink():
                raise InstallError(f'存在上次安装的备份，请先检查：{self.backup}')
            old_executable = bundle_executable(self.target, self.identity) if self.target.exists() else None
            safe_print('INSTALL_PHASE=staging')
            clear_tree(self.staging)
            try:
                expected = {
                    relative: file_hash(ROOT / relative)
                    for relative in VERIFY_FILES
                } if not self.args.skip_http_verify and not self.args.skip_relaunch else {}
                baseline = pyc_inventory(self.source)
                subprocess.run(['ditto', str(self.source), str(self.staging)], check=True, timeout=180)
                self.codesign(self.staging)
                self.verify_files(self.staging / PAYLOAD, expected)
                if pyc_inventory(self.staging) != baseline:
                    raise InstallError('暂存包的 .pyc 清单与源包不一致')
                # Copying and signing take time; check again immediately before stopping anything.
                self.guard(deadline)
                self.update_local_install_receipt('installing')
                self.replace(old_executable, new_executable, baseline, expected)
            finally:
                clear_tree(self.staging)
        safe_print('INSTALL_STATUS=OK')
        self.update_local_install_receipt('ok')
        self.update_install_state('ok')
        if not (self.args.skip_relaunch or self.args.skip_http_verify):
            self.prime_volume_access()


def interrupted(signum, frame):
    if _ACTIVE_INSTALLER is not None and _ACTIVE_INSTALLER.critical:
        _ACTIVE_INSTALLER.deferred_signals.append(signal.Signals(signum).name)
        return
    raise InstallError(f'安装收到 {signal.Signals(signum).name}')


_ACTIVE_INSTALLER = None


def main():
    global _ACTIVE_INSTALLER
    args = parse_args()
    installer = Installer(args)
    if args.detach:
        arguments = list(sys.argv[2:])
        arguments.remove('--detach')
        log = args.log.expanduser().resolve()
        for path in (installer.source, installer.target, installer.staging, installer.backup, installer.install_lock):
            if log == path or path in log.parents:
                raise InstallError(f'安装日志须位于 App 和事务路径之外：{log}')
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('a', encoding='utf-8') as stream:
            child = subprocess.Popen(
                [str(SCRIPT), *arguments], stdin=subprocess.DEVNULL,
                stdout=stream, stderr=subprocess.STDOUT, start_new_session=True,
            )
        existing_after_spawn = _read_install_state(installer.data)
        if not (
            isinstance(existing_after_spawn, dict)
            and existing_after_spawn.get('pid') == child.pid
            and existing_after_spawn.get('status') in {'ok', 'blocked', 'failed'}
        ):
            now = _wall_time()
            write_install_state(installer.data, {
                'status': 'waiting',
                'pid': child.pid,
                'log': str(log),
                'repo_root': str(ROOT),
                'target': str(installer.target),
                'source': str(installer.source),
                'version': _bundle_version(installer.source),
                'started_at': now,
                'updated_at': now,
                'completed_at': None,
                'error': None,
            })
        safe_print(f'INSTALL_STATUS=DETACHED pid={child.pid} log={log}')
        return
    _ACTIVE_INSTALLER = installer
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, interrupted)
    installer.run()


if hasattr(signal, 'SIGPIPE'):
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)

try:
    main()
except GuardBlocked as exc:
    if _ACTIVE_INSTALLER is not None:
        _ACTIVE_INSTALLER.update_local_install_receipt('blocked', error=str(exc))
        _ACTIVE_INSTALLER.update_install_state('blocked', error=str(exc))
    safe_print(f'INSTALL_STATUS=BLOCKED {exc}', file=sys.stderr)
    sys.exit(exc.status)
except (RuntimeError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
    if _ACTIVE_INSTALLER is not None:
        _ACTIVE_INSTALLER.update_local_install_receipt('failed', error=str(exc))
        _ACTIVE_INSTALLER.update_install_state('failed', error=str(exc))
    safe_print(f'INSTALL_STATUS=FAILED {exc}', file=sys.stderr)
    sys.exit(1)
PY
