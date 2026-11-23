"""Own-project TRAE Hook registration and native-channel lifecycle only."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import socket
import stat
import subprocess
import sys
import time

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

DATA_NAME = _identity.DATA_DIR_NAME if _identity else 'session-board-ui'
SOCKET_PREFIX = _identity.TRAE_SOCKET_PREFIX if _identity else 'session-board-trae-'
EVENTS = ('SessionStart','UserPromptSubmit','PreToolUse','Stop')


def atomic_json(path, value):
    import trae_native_install
    trae_native_install.atomic_json(path, value)


def owned_command(command, data):
    try:
        args = shlex.split(command)
        if not args:
            return False
        root = Path(data).resolve()
        first = Path(args[0]).name
        if first == 'sh':
            if len(args) < 3:
                return False
            wrapper = Path(args[1])
            if not wrapper.is_absolute():
                return False
            wrapper_target = wrapper.resolve()
            if wrapper_target not in {root / 'trae' / 'run-python.sh', root / 'run-python.sh'}:
                return False
            index = 2
        elif re.fullmatch(r'python(?:3(?:\.\d+)?)?', first):
            index = 1
        else:
            return False
        while index < len(args) and args[index] in {'-B', '-I'}:
            index += 1
        script = Path(args[index])
        if not script.is_absolute():
            return False
        target = script.resolve()
        return (target == root / 'trae-hook-client.py' or
                target.name == 'trae_hook.py' and root / 'runtime/releases' in target.parents)
    except (ValueError, TypeError, IndexError):
        return False


def merge_hooks(existing, command=None, data=None, workspace=None, *, global_only=False):
    data=Path(data or Path.home()/'.codex'/DATA_NAME)
    value=json.loads(json.dumps(existing))
    if not isinstance(value,dict) or not isinstance(value.get('hooks',{}),dict):
        raise ValueError('Invalid existing TRAE Hooks configuration')
    hooks=value.setdefault('hooks',{})
    for event,groups in list(hooks.items()):
        if not isinstance(groups,list):raise ValueError('Invalid TRAE Hook event list')
        retained=[]
        for group in groups:
            if not isinstance(group,dict) or not isinstance(group.get('hooks'),list):raise ValueError('Invalid TRAE Hook group')
            entries=[]
            for hook in group['hooks']:
                own=isinstance(hook,dict) and owned_command(hook.get('command',''),data)
                if own and workspace is not None:
                    args=shlex.split(hook.get('command',''))
                    own=args[-2:]==['--workspace',str(workspace)]
                elif own and global_only:
                    args=shlex.split(hook.get('command',''))
                    own='--workspace' not in args
                if not own:entries.append(hook)
            if entries:retained.append({**group,'hooks':entries})
        hooks[event]=retained
    if command is not None:
        for event in EVENTS:
            entry={'hooks':[{'type':'command','command':command,'timeout':60}]}
            if event=='PreToolUse':entry['matcher']='*'
            hooks.setdefault(event,[]).append(entry)
    return value


def global_registered(data):
    path = Path(data) / 'trae-installations.json'
    if not path.is_file():
        return False
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return bool(isinstance(value, dict) and value.get('global'))


def registrations(data):
    data=Path(data)
    records=[]
    path=data/'trae-installations.json'
    if path.is_file():
        value=json.loads(path.read_text())
        records.extend(value.get('workspaces',[]))
    native=data/'trae-native-workspaces.json'
    if native.is_file():
        for workspace in json.loads(native.read_text()).get('workspaces',[]):
            if not any(item.get('workspace')==workspace for item in records):
                records.append({'workspace':workspace,'hooks_path':str(Path(workspace)/'.trae/hooks.json')})
    return records


def native_lifecycle(data, operation):
    data=Path(data).resolve();results=[]
    native=data/'trae-native-workspaces.json'
    workspaces=json.loads(native.read_text()).get('workspaces',[]) if native.is_file() else []
    for raw in sorted(set(workspaces)):
        workspace=str(Path(raw).resolve())
        key=hashlib.sha256(workspace.encode()).hexdigest()[:16]
        endpoint=Path('/tmp')/(SOCKET_PREFIX+str(os.getuid())+'-'+key+'.sock')
        if not endpoint.exists():continue
        info=endpoint.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=os.getuid():raise RuntimeError('Unrecognized TRAE channel owner')
        token=(data/'token').read_text().strip()
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            try:client.connect(str(endpoint))
            except (FileNotFoundError,ConnectionRefusedError):continue
            client.sendall((json.dumps({'protocol':1,'workspace':workspace,'token':token,'method':operation})+'\n').encode())
            response=b''
            while b'\n' not in response and len(response)<262144:
                chunk=client.recv(8192)
                if not chunk:raise RuntimeError('TRAE lifecycle receipt was interrupted')
                response+=chunk
        result=json.loads(response.split(b'\n',1)[0])
        if result.get('data_dir')!=str(data):raise RuntimeError('TRAE extension must reload this project lifecycle protocol before uninstall')
        if result.get('pending_requests',0):raise RuntimeError('Original TRAE conversation has a pending request; wait before uninstall')
        if operation=='shutdown' and not result.get('ok'):raise RuntimeError('TRAE channel did not confirm shutdown')
        results.append({'workspace':workspace,**result})
    return results


def ensure_idle(data):return native_lifecycle(data,'health')

def shutdown(data):return native_lifecycle(data,'shutdown')


def uninstall(data):
    """Remove only this project's registered Hook entries and extension ID."""
    import trae_native_install
    data=Path(data).resolve();changed=[]
    records=registrations(data)
    candidates={}
    for item in records:
        workspace=Path(item['workspace']).resolve()
        expected=workspace/'.trae/hooks.json'
        if item.get('hooks_path') and Path(item['hooks_path']).resolve()!=expected:
            raise ValueError('TRAE Hook registration path does not match its workspace')
        candidates[str(expected)]=None
        if item.get('global_hooks_path'):
            candidate=Path(item['global_hooks_path']).resolve()
            allowed={data.parent.parent/'.trae-cn/hooks.json',data.parent.parent/'.trae/hooks.json'}
            if candidate not in allowed:raise ValueError('Unrecognized TRAE user Hook registration')
            candidates[str(candidate)]=True
    # Legacy installs can have a workspace-scoped user Hook without a registry.
    home=data.parent.parent
    for parent in (home/'.trae-cn',home/'.trae'):
        candidate=parent/'hooks.json'
        if candidate.is_file():candidates[str(candidate)]=True
    for raw in sorted(candidates):
        path=Path(raw)
        if not path.is_file():continue
        existing=json.loads(path.read_text());updated=merge_hooks(existing,data=data)
        if updated!=existing:
            backup=data/'trae-uninstall-reports'/str(time.time_ns())/path.name
            atomic_json(backup,existing);atomic_json(path,updated);changed.append(str(path))
    extension=None
    if records or (data/'trae-native-workspaces.json').is_file():
        extension=trae_native_install.uninstall(data)
    registry=data/'trae-installations.json'
    if registry.is_file():
        try:
            reg_val=json.loads(registry.read_text())
            if isinstance(reg_val,dict) and (reg_val.get('global') or reg_val.get('workspaces')):
                reg_val['global']=False
                reg_val['workspaces']=[]
                atomic_json(registry,reg_val)
        except (OSError,ValueError):
            pass
    return {'hooks_removed':changed,'extension':extension,'data_preserved':str(data)}


def hook_plan(workspace=None, data=None, *, scope='user', native_channel=False):
    if data is None:
        raise ValueError('TRAE data directory is required')
    data=Path(data).resolve()
    is_global = workspace is None or (isinstance(workspace, str) and not workspace.strip())
    location=json.loads((data/'runtime-location.json').read_text())
    runtime=Path(location['root']).resolve()
    if data/'runtime/releases' not in runtime.parents or not (runtime/'scripts/trae_hook.py').is_file():
        raise ValueError('Install this project runtime before its TRAE integration')
    if (data/'service-disabled.json').is_file():raise ValueError('This project is uninstalled; install it before enabling TRAE')
    home=Path.home() if data.parent.name == 'Application Support' else data.parent.parent
    global_path=home/('.trae-cn' if (home/'.trae-cn').is_dir() else '.trae')/'hooks.json'
    runner=data/'trae'/'run-python.sh'
    command=shlex.join(['/bin/sh',str(runner),'-B',str(data/'trae-hook-client.py')])
    if is_global:
        files=[{'path':str(global_path),'command':command,'workspace_filter':None,'global_only':True}]
        result={'workspace':None,'global':True,'data_dir':str(data),'runtime_root':str(runtime),
                'scope':'user','files':files,'native_channel':False,'original_session_only':True}
        for item in files:
            path=Path(item['path']);existing=json.loads(path.read_text()) if path.is_file() else {}
            item['hooks']=merge_hooks(existing,item['command'],data,None,global_only=True)
        return result
    workspace=Path(workspace).resolve()
    if not workspace.is_dir():raise ValueError('TRAE workspace does not exist')
    files=[]
    if scope in {'project','both'}:
        files.append({'path':str(workspace/'.trae/hooks.json'),'command':command,'workspace_filter':None})
    if scope in {'user','both'}:
        files.append({'path':str(global_path),'command':command+' --workspace '+shlex.quote(str(workspace)),
                      'workspace_filter':str(workspace)})
    if not files:raise ValueError('Invalid TRAE Hook scope')
    result={'workspace':str(workspace),'global':False,'data_dir':str(data),'runtime_root':str(runtime),
            'scope':scope,'files':files,'native_channel':native_channel,'original_session_only':True}
    for item in files:
        path=Path(item['path']);existing=json.loads(path.read_text()) if path.is_file() else {}
        item['hooks']=merge_hooks(existing,item['command'],data,item['workspace_filter'])
    if native_channel:
        import trae_native_install
        trae_native_install.verify_contract()
        result['extension_id']=trae_native_install.EXTENSION_ID
    return result


def install_hooks(plan):
    import trae_native_install
    data=Path(plan['data_dir']).resolve()
    if (data/'service-disabled.json').is_file():raise ValueError('This project is uninstalled')
    report=data/'trae-install-reports'/str(time.time_ns());report.mkdir(parents=True,mode=0o700)
    source=Path(__file__).with_name('trae_hook_client.py')
    client=data/'trae-hook-client.py'
    # A stable own-data client resolves only this project's current runtime.
    body=source.read_bytes()
    temporary=client.with_name('.trae-hook-client-'+str(time.time_ns()))
    temporary.write_bytes(body);os.chmod(temporary,0o600);os.replace(temporary,client)
    runner_source=Path(__file__).with_name('run-python.sh')
    runner_dir=data/'trae'
    if runner_dir.is_symlink():
        raise ValueError('TRAE hook helper directory must not be a symlink')
    runner_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
    runner=runner_dir/'run-python.sh'
    runner_tmp=runner.with_name('.run-python-'+str(time.time_ns()))
    runner_tmp.write_bytes(runner_source.read_bytes());os.chmod(runner_tmp,0o755);os.replace(runner_tmp,runner)
    changed=[]
    for item in plan['files']:
        path=Path(item['path']);existing=json.loads(path.read_text()) if path.is_file() else {}
        is_global_item = bool(item.get('global_only'))
        updated=merge_hooks(existing,item['command'],data,item['workspace_filter'],global_only=is_global_item)
        if updated!=existing:
            prefix = 'user-global-' if is_global_item else ('user-' if item['workspace_filter'] else 'project-')
            atomic_json(report/(prefix+'hooks-before.json'),existing)
            atomic_json(path,updated);changed.append(str(path))
    registry=data/'trae-installations.json'
    value=json.loads(registry.read_text()) if registry.is_file() else {'workspaces':[]}
    if plan.get('global'):
        value['global'] = True
        value['global_hooks_path'] = plan['files'][0]['path']
        value.setdefault('workspaces', [])
        atomic_json(registry, value)
        result={'ok':True,'workspace':None,'global':True,'hooks_changed':changed,'scope':'user',
                'runtime_root':plan['runtime_root'],'report_dir':str(report),'window_reloaded':False}
        atomic_json(report/'report.json',result)
        return result
    entries=value.setdefault('workspaces',[])
    entries[:]=[entry for entry in entries if entry.get('workspace')!=plan['workspace']]
    record={'workspace':plan['workspace'],'scope':plan['scope']}
    for item in plan['files']:
        record['global_hooks_path' if item['workspace_filter'] else 'hooks_path']=item['path']
    entries.append(record);atomic_json(registry,value)
    result={'ok':True,'workspace':plan['workspace'],'hooks_changed':changed,'scope':plan['scope'],
            'runtime_root':plan['runtime_root'],'report_dir':str(report),'window_reloaded':False}
    if plan['native_channel']:
        result['native_channel']=trae_native_install.apply(plan['workspace'],data,
            report/(trae_native_install.EXTENSION_ID+'-'+trae_native_install.extension_version()+'.vsix'))
    atomic_json(report/'report.json',result)
    return result



def reinstall_registered(data):
    """Restore only the retained own-project integration selections."""
    data=Path(data).resolve()
    result={'ok':True,'restored':[],'failed':[]}
    try:
        native_config=data/'trae-native-workspaces.json'
        configured=json.loads(native_config.read_text()) if native_config.is_file() else {'workspaces':[]}
        native_raw=configured.get('workspaces')
        if not isinstance(native_raw,list) or any(not isinstance(item,str) for item in native_raw):
            raise ValueError('Invalid retained native workspace authorization')
        native_enabled={str(Path(item).resolve()) for item in native_raw}
        records=registrations(data)
        has_global=global_registered(data)
    except (OSError,ValueError,TypeError,KeyError) as exc:
        return {'ok':False,'restored':[],'failed':[{'phase':'registration','error':str(exc)[:1000]}]}
    if has_global:
        try:
            gplan=hook_plan(None,data,scope='user',native_channel=False)
            greceipt=install_hooks(gplan)
            if greceipt.get('ok') is not True:
                raise RuntimeError('Formal global TRAE integration restoration was not confirmed')
            result['restored'].append({'workspace':None,'global':True,'scope':'user',
                                       'native_channel':False,'hooks_changed':greceipt.get('hooks_changed',[])})
        except Exception as exc:
            result['ok']=False
            result['failed'].append({'workspace':None,'phase':'restore','restored':False,'error':str(exc)[:1000]})
    seen=set()
    for record in records:
        raw=record.get('workspace') if isinstance(record,dict) else None
        try:
            if not isinstance(raw,str) or not raw:
                raise ValueError('Invalid retained TRAE workspace')
            workspace=Path(raw).resolve()
            if str(workspace) in seen:continue
            seen.add(str(workspace))
            if not workspace.is_dir():raise ValueError('Retained TRAE workspace no longer exists')
            scope=record.get('scope') or ('both' if record.get('hooks_path') and record.get('global_hooks_path')
                                         else 'user' if record.get('global_hooks_path') else 'project')
            native_channel=str(workspace) in native_enabled
            # The formal plan revalidates the installed runtime, workspace and,
            # only for previously enabled native channels, the real host contract.
            plan=hook_plan(workspace,data,scope=scope,native_channel=native_channel)
            receipt=install_hooks(plan)
            if receipt.get('ok') is not True:raise RuntimeError('Formal TRAE integration restoration was not confirmed')
            result['restored'].append({'workspace':str(workspace),'scope':scope,
                'native_channel':native_channel,'hooks_changed':receipt.get('hooks_changed',[]),
                'extension':(receipt.get('native_channel') or {}).get('extension')})
        except Exception as exc:
            result['ok']=False
            result['failed'].append({'workspace':raw,'phase':'restore','restored':False,
                                     'error':str(exc)[:1000]})
    return result
