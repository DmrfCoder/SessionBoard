"""Bounded board startup and verified, idle-only LaunchAgent replacement.

Port ownership and the responding process identity are checked independently of
launchctl's command status. This module never initializes or updates workflow DBs.
"""
import argparse
from contextlib import closing,contextmanager
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib import error, request

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

SERVICE=_identity.SERVICE if _identity else 'session-board'
LABEL=_identity.LAUNCHD_LABEL if _identity else 'com.codex.session-board-ui'
PORT=_identity.DEFAULT_PORT if _identity else 50544
SERVICE_OWNER_FILE='service-owner.json'
DEFAULT_APP_BUNDLE_ID='net.jofun.tatai'
ACTIVE_EVENTS=('queued','dispatching','running','writing','recovering',
               'waiting_relay','waiting_task','write_retry')


class ServiceControlError(RuntimeError):
    pass


class _PausedByApp(ServiceControlError):
    pass


def _root(value=None):
    root=Path(value or Path(__file__).resolve().parents[1]).resolve()
    if not (root/'scripts/server.py').is_file():
        raise ServiceControlError('Expected plugin root has no scripts/server.py: '+str(root))
    return root


def _data_dir(value=None):
    env_key=_identity.ENV_DATA_DIR if _identity else 'BOARD_DATA_DIR'
    return Path(value or os.environ.get(env_key) or _default_data_dir()).resolve()


def _default_data_dir():
    if _identity is not None:
        return (Path.home()/_identity.DATA_DIR_PARENT/_identity.DATA_DIR_NAME).resolve()
    return (Path.home()/'.codex/session-board-ui').resolve()


def read_service_owner(data_dir=None):
    """Read `<data_dir>/service-owner.json` when present and valid; otherwise None."""
    path=_data_dir(data_dir)/SERVICE_OWNER_FILE
    if path.is_symlink() or not path.is_file():
        return None
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):
        return None
    return value if isinstance(value,dict) else None


def write_service_owner(data_dir=None,owner='app',bundle_id=DEFAULT_APP_BUNDLE_ID,paused=False):
    """Atomically persist `<data_dir>/service-owner.json` with mode 0600."""
    if not isinstance(owner,str) or not owner.strip():
        raise ValueError('owner must be a non-empty string')
    if not isinstance(paused,bool):
        raise ValueError('paused must be a boolean')
    data=_data_dir(data_dir)
    data.mkdir(mode=0o700,parents=True,exist_ok=True)
    payload={'schema':1,'owner':owner.strip(),'paused':paused,'updated_at':time.time()}
    if bundle_id is not None:
        payload['bundle_id']=str(bundle_id)
    target=data/SERVICE_OWNER_FILE
    fd,temporary=tempfile.mkstemp(prefix='.'+SERVICE_OWNER_FILE+'.',dir=str(data))
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as output:
            output.write(json.dumps(payload,ensure_ascii=False,indent=2)+'\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary,target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return payload


def _diagnostic(data_dir,action,message):
    """Keep failed hook startup visible without changing workflow state."""
    try:
        data=_data_dir(data_dir);data.mkdir(mode=0o700,parents=True,exist_ok=True)
        descriptor=os.open(str(data/'service-control.log'),os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)
        with os.fdopen(descriptor,'w') as output:
            output.write(json.dumps({'time':time.time(),'action':action,'error':str(message)},ensure_ascii=False)+'\n')
    except OSError:
        print('service-control '+action+': '+str(message),file=sys.stderr)


def _plist_path():
    return Path.home()/'Library/LaunchAgents'/str(LABEL+'.plist')


def _domain():
    return 'gui/'+str(os.getuid())


def _job():
    return _domain()+'/'+LABEL


def _remaining(deadline):
    remaining=deadline-time.monotonic()
    if remaining<=0:raise ServiceControlError('Timed out waiting for the expected board process')
    return remaining


@contextmanager
def _control_lock(data_dir=None,timeout=2,shared=False):
    data=_data_dir(data_dir);data.mkdir(mode=0o700,parents=True,exist_ok=True)
    descriptor=os.open(str(data/'service-control.lock'),os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    deadline=time.monotonic()+max(0,timeout)
    try:
        while True:
            try:
                fcntl.flock(descriptor,(fcntl.LOCK_SH if shared else fcntl.LOCK_EX)|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic()>=deadline:raise ServiceControlError('Board startup or replacement is already in progress')
                time.sleep(min(0.05,deadline-time.monotonic()))
        yield
    finally:
        os.close(descriptor)


def startup_lock(data_dir=None,timeout=2):
    """Serialize hooks and deployments for this board's shared data directory."""
    return _control_lock(data_dir,timeout)


def admission_lock(data_dir=None,timeout=0):
    """Guard event admission; fail promptly while a replacement owns the lock."""
    return _control_lock(data_dir,timeout,shared=True)


def _run(arguments,deadline):
    try:
        return subprocess.run(arguments,capture_output=True,text=True,
            timeout=min(2,_remaining(deadline)),env={**os.environ,'LC_ALL':'C'})
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise ServiceControlError('Service command failed: '+arguments[0]+': '+str(exc)) from exc


def _expected_version(root):
    from service_runtime import build_version
    return build_version(root)


_LOOPBACK_OPENER = request.build_opener(request.ProxyHandler({}))


def _health(deadline):
    try:
        with _LOOPBACK_OPENER.open('http://127.0.0.1:'+str(PORT)+'/health?scope=runtime',timeout=min(0.5,_remaining(deadline))) as response:
            value=json.loads(response.read(65537))
        return value if isinstance(value,dict) else None
    except (OSError,ValueError,error.URLError):return None


def _health_pid(value,root,version,data_dir=None,allow_missing_data_dir=False):
    if not isinstance(value,dict) or value.get('service')!=SERVICE:return None
    runtime=value.get('runtime')
    if not isinstance(runtime,dict) or runtime.get('version')!=version:return None
    try:
        if (not isinstance(runtime['root'],str) or not Path(runtime['root']).is_absolute()
                or Path(runtime['root']).resolve()!=root):return None
        if data_dir is not None:
            if 'data_dir' not in runtime:
                if not allow_missing_data_dir:return None
            elif (not isinstance(runtime['data_dir'],str) or not Path(runtime['data_dir']).is_absolute()
                    or Path(runtime['data_dir']).resolve()!=_data_dir(data_dir)):return None
    except (KeyError,TypeError,ValueError,OSError):return None
    pid=value.get('pid',runtime.get('pid'))
    if type(pid) is not int or pid<=0:return None
    if 'pid' in runtime and (type(runtime['pid']) is not int or runtime['pid']!=pid):return None
    return pid


def _listener_pids(deadline):
    result=_run(['lsof','-nP','-t','-iTCP:'+str(PORT),'-sTCP:LISTEN'],deadline)
    if result.returncode not in {0,1} or (result.returncode==1 and result.stderr.strip()):
        raise ServiceControlError('Cannot inspect the board listener: '+result.stderr.strip())
    try:pids=sorted({int(line) for line in result.stdout.splitlines() if line.strip()})
    except ValueError as exc:raise ServiceControlError('Invalid listener PID response') from exc
    if any(pid<=0 for pid in pids):raise ServiceControlError('Invalid listener PID response')
    if len(pids)>1:raise ServiceControlError('Multiple processes listen on the board port; refusing replacement')
    return pids


def _launch_info(deadline):
    result=_run(['launchctl','print',_job()],deadline)
    if result.returncode:return None
    match=re.search(r'^\s*pid = (\d+)\s*$',result.stdout,re.M)
    return {'pid':int(match[1]) if match else None}


def _process_identity(pid,deadline):
    result=_run(['ps','-p',str(pid),'-o','uid=,lstart=,command='],deadline)
    if result.returncode or not result.stdout.strip():return None
    line=result.stdout.splitlines()[0].strip()
    first=line.split(None,1)
    try:uid=int(first[0])
    except ValueError as exc:raise ServiceControlError('Invalid process owner response') from exc
    if len(first)<2:return None
    match=re.match(r'^(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+(.+)$',first[1])
    if not match:return None
    return {'pid':pid,'uid':uid,'started_at':match[1],'command':match[2]}


def _is_python_exe_name(path_str):
    return bool(re.fullmatch(r'python(?:\d+(?:\.\d+)*)?', Path(path_str).name, re.I))


def _python_server_command(command,root):
    if not isinstance(command, str) or not command.strip():
        return False
    expected_resolved = (root / 'scripts/server.py').resolve()
    # `ps -o command=` joins argv with unquoted spaces, including spaces inside
    # `~/Library/Application Support/Tower/...`. Check exact script suffix first.
    for candidate_script in {str(root / 'scripts/server.py'), str(expected_resolved)}:
        suffix = ' ' + candidate_script
        if command.endswith(suffix):
            exe = command[:-len(suffix)].strip()
            if exe and Path(exe).is_absolute() and _is_python_exe_name(exe):
                return True
    try:
        arguments = shlex.split(command)
    except ValueError:
        return False
    return (len(arguments) == 2 and _is_python_exe_name(arguments[0])
            and Path(arguments[1]).is_absolute() and Path(arguments[1]).resolve() == expected_resolved)


def _verified_listener(root,deadline):
    pids=_listener_pids(deadline)
    if not pids:return None
    identity=_process_identity(pids[0],deadline)
    if (not identity or identity['uid']!=os.getuid()
            or not _python_server_command(identity['command'],root)):
        raise ServiceControlError('Board port belongs to an unverified process; it will not be stopped')
    return identity


def _validate_plist(path,root):
    try:
        with path.open('rb') as stream:value=plistlib.load(stream)
        arguments=value['ProgramArguments']
        if (value['Label']!=LABEL or not isinstance(arguments,list)
                or not all(isinstance(item,str) for item in arguments)
                or len(arguments)!=2 or Path(arguments[1]).resolve()!=root/'scripts/server.py'
                or not re.fullmatch(r'python(?:\d+(?:\.\d+)*)?',Path(arguments[0]).name,re.I)):
            raise ValueError('LaunchAgent does not point to the expected Python server')
    except (OSError,ValueError,KeyError,TypeError,plistlib.InvalidFileException) as exc:
        raise ServiceControlError('Invalid board LaunchAgent: '+str(exc)) from exc


def _ready(root,version,deadline,managed,data_dir=None):
    body=_health(deadline);pid=_health_pid(body,root,version,_data_dir(data_dir))
    if pid is None:return None
    listener=_verified_listener(root,deadline)
    if not listener or listener['pid']!=pid:return None
    if managed:
        job=_launch_info(deadline)
        if not job or job['pid']!=pid:return None
    return {'ok':True,'pid':pid,'runtime':body['runtime'],'managed':managed}


def _wait_ready(root,version,deadline,managed,process=None,data_dir=None):
    while True:
        result=_ready(root,version,deadline,managed,data_dir)
        if result:return result
        if process is not None and process.poll() is not None:
            raise ServiceControlError('Standalone board exited before readiness')
        time.sleep(min(0.1,_remaining(deadline)))


def _launch(command,deadline):
    result=_run(command,deadline)
    if result.returncode:
        raise ServiceControlError('launchctl failed: '+result.stderr.strip())


def ensure_server(root=None,data_dir=None,timeout=2):
    """Hooks never create a detached competitor to an installed LaunchAgent or app supervisor."""
    try:
        data=_data_dir(data_dir)
        if (data/'service-disabled.json').is_file():
            raise ServiceControlError('This project was uninstalled; explicit installation is required')
        owner_info=read_service_owner(data)
        if isinstance(owner_info,dict) and owner_info.get('owner')=='app':
            if owner_info.get('paused') is True:
                raise _PausedByApp('Service is paused by app')
            root=_root(root);version=_expected_version(root)
            deadline=time.monotonic()+timeout
            if _ready(root,version,deadline,False,data):
                return True
            raise ServiceControlError('Board service is managed by the app and is not ready')
        root=_root(root);version=_expected_version(root)
        deadline=time.monotonic()+timeout
        with startup_lock(data,_remaining(deadline)):
            plist=_plist_path();managed=plist.is_file()
            if managed:_validate_plist(plist,root)
            if _ready(root,version,deadline,managed,data):return True
            # A healthy old build, foreign process or unmanaged board must be
            # explicitly replaced. A hook cannot terminate work or start a peer.
            listener=_verified_listener(root,deadline)
            if listener:
                raise ServiceControlError('Existing listener PID '+str(listener['pid'])+
                    ' is not the expected runtime version/root/data_dir/LaunchAgent owner; '
                    'refusing hook replacement. Use the explicit restart command')
            if managed:
                if _launch_info(deadline) is None:
                    _launch(['launchctl','bootstrap',_domain(),str(plist)],deadline)
                _launch(['launchctl','kickstart',_job()],deadline)
                _wait_ready(root,version,deadline,True,data_dir=data)
            else:
                log=data/'server.log'
                env_key=_identity.ENV_DATA_DIR if _identity else 'BOARD_DATA_DIR'
                with log.open('ab') as output:
                    process=subprocess.Popen([sys.executable,str(root/'scripts/server.py')],
                        stdin=subprocess.DEVNULL,stdout=output,stderr=output,
                        start_new_session=True,close_fds=True,
                        env={**os.environ,'PLUGIN_DATA':str(data),env_key:str(data)})
                _wait_ready(root,version,deadline,False,process,data)
        return True
    except _PausedByApp:
        return False
    except (ServiceControlError,OSError,ValueError) as exc:
        _diagnostic(data_dir,'ensure_server',exc)
        return False


def _assert_idle(data):
    # Only this project's durable requests are relevant. Never inspect LarkAI DBs.
    receipts=data/'native-receipts'
    if receipts.is_dir():
        import json
        for path in receipts.glob('*.json'):
            try: row=json.loads(path.read_text())
            except (OSError,ValueError): continue
            if row.get('state') in {'dispatching','sending'}:
                raise ServiceControlError('A native request is in flight; wait before service replacement')


ensure_running = ensure_server


def _stop_health(listener,root,data,deadline,legacy_data_dir_migration,legacy_runtime_version,managed_check=True):
    if listener is None:return
    body=_health(deadline);runtime=body.get('runtime') if isinstance(body,dict) else None
    if not isinstance(runtime,dict) or not isinstance(runtime.get('version'),str) or not runtime['version']:
        raise ServiceControlError('Listener runtime health is unavailable; refusing to stop it')
    missing='data_dir' not in runtime
    if missing and not legacy_data_dir_migration:
        raise ServiceControlError('Listener health is missing runtime.data_dir; explicit legacy data-dir migration is required')
    version=legacy_runtime_version if missing else runtime['version']
    if _health_pid(body,root,version,data,allow_missing_data_dir=missing and legacy_data_dir_migration)!=listener['pid']:
        raise ServiceControlError('Listener health root/version/PID/data_dir does not match the requested service; refusing replacement')
    if missing and managed_check:
        job=_launch_info(deadline)
        if not job or job['pid']!=listener['pid']:
            raise ServiceControlError('Legacy migration requires health PID, listener PID and LaunchAgent PID to match')


def restart(root=None,data_dir=None,timeout=30,*,legacy_data_dir_migration=False,legacy_runtime_version=None):
    """Replace only this user's exact server, and verify the responding build."""
    deadline=time.monotonic()+timeout;root=_root(root);data=_data_dir(data_dir)
    if legacy_data_dir_migration:
        if data!=_default_data_dir():raise ServiceControlError('Legacy data-dir migration is allowed only for the canonical default data directory')
        if not isinstance(legacy_runtime_version,str) or not re.fullmatch(r'[0-9a-f]{64}',legacy_runtime_version):
            raise ServiceControlError('Legacy migration requires the independently recorded legacy runtime version')
    elif legacy_runtime_version is not None:
        raise ServiceControlError('A legacy runtime version requires explicit legacy data-dir migration')
    version=_expected_version(root);plist=_plist_path()
    _validate_plist(plist,root)
    with startup_lock(data,_remaining(deadline)):
        _assert_idle(data)
        # Check for an unrelated listener before disturbing the managed job.
        original_listener=_verified_listener(root,deadline)
        _stop_health(original_listener,root,data,deadline,legacy_data_dir_migration,legacy_runtime_version)
        if _launch_info(deadline) is not None:
            _launch(['launchctl','bootout',_job()],deadline)
        _assert_idle(data)
        listener=_verified_listener(root,deadline)
        if listener:
            if listener!=original_listener:
                raise ServiceControlError('Listener identity changed during replacement; refusing to stop the new process')
            _stop_health(listener,root,data,deadline,legacy_data_dir_migration,legacy_runtime_version,managed_check=False)
            current=_process_identity(listener['pid'],deadline)
            if current!=listener:raise ServiceControlError('Listener identity changed before termination; refusing to stop it')
            _assert_idle(data)
            try:os.kill(listener['pid'],signal.SIGTERM)
            except ProcessLookupError:pass
            while _process_identity(listener['pid'],deadline)==listener:
                time.sleep(min(0.1,_remaining(deadline)))
        while _listener_pids(deadline):
            time.sleep(min(0.1,_remaining(deadline)))
        _launch(['launchctl','bootstrap',_domain(),str(plist)],deadline)
        return _wait_ready(root,version,deadline,True,data_dir=data)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['restart'])
    parser.add_argument('--root',type=Path)
    parser.add_argument('--data-dir',type=Path)
    parser.add_argument('--timeout',type=float,default=30)
    parser.add_argument('--legacy-data-dir-migration',action='store_true',
        help='Allow only an old listener missing data_dir, at the canonical default directory')
    parser.add_argument('--legacy-runtime-version',
        help='Independently audited 64-character version of that old managed listener')
    arguments=parser.parse_args(argv)
    if not 0<arguments.timeout<=300:parser.error('--timeout must be between 0 and 300 seconds')
    try:
        result=restart(arguments.root,arguments.data_dir,arguments.timeout,
            legacy_data_dir_migration=arguments.legacy_data_dir_migration,
            legacy_runtime_version=arguments.legacy_runtime_version)
    except (ServiceControlError,OSError,ValueError) as exc:
        _diagnostic(arguments.data_dir,'restart',exc)
        print(json.dumps({'ok':False,'error':str(exc)},ensure_ascii=False),file=sys.stderr)
        return 1
    print(json.dumps(result,ensure_ascii=False));return 0


if __name__=='__main__':sys.exit(main())
