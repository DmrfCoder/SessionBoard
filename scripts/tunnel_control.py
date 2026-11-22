"""Manage the board-owned reverse tunnel independently of LarkAI."""
import os
from pathlib import Path
import plistlib
import subprocess
import time

LABEL='com.codex.session-board-tunnel'


def plist_path():
    return Path.home()/'Library/LaunchAgents'/str(LABEL+'.plist')


def _run(*args, optional=False):
    r=subprocess.run(['launchctl',*args],capture_output=True,text=True,timeout=15)
    if r.returncode and not optional:
        raise RuntimeError('Tunnel service command failed: '+r.stderr[:300])
    return r


def _bootstrap(domain, plist):
    # Right after bootout launchd may still be tearing the old job down and
    # answers "Bootstrap failed: 5: Input/output error"; that clears in a moment.
    for attempt in range(8):
        r=_run('bootstrap',domain,str(plist),optional=True)
        if not r.returncode:
            return r
        time.sleep(0.5*(attempt+1))
    raise RuntimeError('Tunnel service command failed: '+r.stderr[:300])


def _owned(value, data, allow_legacy=False):
    args=value.get('ProgramArguments') or []
    if value.get('Label')!=LABEL or len(args)!=2 or args[0]!='/bin/sh':
        raise ValueError('Unrecognized tunnel service')
    script=Path(args[1]).resolve()
    own=(data/'runtime/releases').resolve() in script.parents and script.name=='board_tunnel.sh'
    legacy=(Path.home()/'.codex/plugins/cache/personal/codex-session-board/0.1.0/scripts/board_tunnel.sh').resolve()
    if not own and not (allow_legacy and script==legacy):
        raise ValueError('Tunnel does not belong to this board installation')


def install(root, data, report_dir=None):
    root,data=Path(root).resolve(),Path(data).resolve()
    if not (data/'remote-personal-url').is_file():
        return {'enabled':False}
    p=plist_path()
    if p.exists():
        stat=p.stat()
        if stat.st_uid!=os.getuid() or stat.st_mode&0o022:
            raise ValueError('Tunnel plist ownership or mode is unsafe')
        previous=p.read_bytes(); value=plistlib.loads(previous)
        _owned(value,data,allow_legacy=True)
        if report_dir:
            (Path(report_dir)/'tunnel-before.plist').write_bytes(previous)
    else:
        value={'Label':LABEL,'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':10}
    value.update(ProgramArguments=['/bin/sh',str(root/'scripts/board_tunnel.sh')],
                 StandardOutPath=str(data/'tunnel.stdout.log'),
                 StandardErrorPath=str(data/'tunnel.stderr.log'))
    value.setdefault('EnvironmentVariables',{})['BOARD_DATA_DIR']=str(data)
    domain='gui/'+str(os.getuid())
    _run('bootout',domain+'/'+LABEL,optional=True)
    p.write_bytes(plistlib.dumps(value));p.chmod(0o600)
    _bootstrap(domain,p)
    return {'enabled':True,'label':LABEL,'root':str(root)}


def uninstall(data):
    p=plist_path()
    if not p.exists():return False
    _owned(plistlib.loads(p.read_bytes()),Path(data).resolve())
    _run('bootout','gui/'+str(os.getuid())+'/'+LABEL,optional=True)
    p.unlink()
    return True


def restore(report_dir, data):
    """Undo only the tunnel replacement recorded in this installation report."""
    p=plist_path(); backup=Path(report_dir)/'tunnel-before.plist'
    if p.exists():
        _owned(plistlib.loads(p.read_bytes()),Path(data).resolve())
        _run('bootout','gui/'+str(os.getuid())+'/'+LABEL,optional=True)
    if backup.is_file():
        previous=backup.read_bytes()
        _owned(plistlib.loads(previous),Path(data).resolve(),allow_legacy=True)
        p.write_bytes(previous);p.chmod(0o600)
        _bootstrap('gui/'+str(os.getuid()),p)
    else:
        p.unlink(missing_ok=True)
