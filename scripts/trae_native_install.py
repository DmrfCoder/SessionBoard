"""Package and install the managed local extension through TRAE's extension CLI."""
import hashlib
import json
from pathlib import Path
import subprocess
import zipfile

def atomic_json(path, value):
    import os
    import uuid
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name+'.'+uuid.uuid4().hex)
    fd = os.open(temp, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as output:
        output.write(json.dumps(value, ensure_ascii=False))
        output.flush(); os.fsync(output.fileno())
    os.replace(temp, path)


EXTENSION_ID = 'session-board-local.session-board-original-session'
SOURCE = Path(__file__).with_name('trae_native_extension')
APP_ROOT = Path('/Applications/Trae CN.app/Contents/Resources/app')
CLI = APP_ROOT/'bin/trae-cn'


def extension_version():
    return json.loads((SOURCE/'package.json').read_text())['version']


def verify_contract():
    contract = json.loads((SOURCE/'contract.json').read_text())
    root = APP_ROOT/'node_modules/@byted-icube/ai-modules-chat/dist'
    version_changed = 'TRAE 原生命令版本已变化，必须重新核验后再安装'
    for name, expected in contract['files'].items():
        try:
            content = (root/name).read_bytes()
        except FileNotFoundError as error:
            raise ValueError(version_changed) from error
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(version_changed)
    return contract


def package(output):
    verify_contract()
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = '''<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
<Metadata><Identity Language="en-US" Id="session-board-original-session" Version="VERSION" Publisher="session-board-local"/>
<DisplayName>Session Board Original Session Channel</DisplayName><Description xml:space="preserve">Original TRAE session delivery</Description>
<Properties><Property Id="Microsoft.VisualStudio.Code.Engine" Value="^1.95.0"/></Properties></Metadata>
<Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation><Dependencies/>
<Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/></Assets>
</PackageManifest>'''.replace('VERSION',extension_version())
    types = '''<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="json" ContentType="application/json"/><Default Extension="cjs" ContentType="application/javascript"/>
<Default Extension="vsixmanifest" ContentType="text/xml"/></Types>'''
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('extension.vsixmanifest', manifest)
        archive.writestr('[Content_Types].xml', types)
        for path in sorted(SOURCE.iterdir()):
            if path.is_file():
                archive.write(path, 'extension/'+path.name)
    return str(output)


def installed_extensions():
    result=subprocess.run([str(CLI),'--list-extensions','--show-versions'],capture_output=True,text=True,timeout=30)
    if result.returncode:raise RuntimeError('Cannot inspect installed TRAE extensions: '+result.stderr[:200])
    return {line.rsplit('@',1)[0]:line.rsplit('@',1)[1] for line in result.stdout.splitlines() if '@' in line}


def apply(workspace, data, output):
    workspace=str(Path(workspace).resolve());data=Path(data).resolve()
    if (data/'service-disabled.json').is_file():raise ValueError('This project is uninstalled')
    vsix=package(output)  # Verify the actual native contract before changing authorization.
    config=data/'trae-native-workspaces.json'
    previous=config.read_bytes() if config.is_file() else None
    value=json.loads(previous) if previous is not None else {'workspaces':[]}
    if not isinstance(value.get('workspaces'),list):raise ValueError('Invalid native workspace authorization')
    value['workspaces']=sorted(set(value['workspaces'])|{workspace})
    atomic_json(config,value)
    try:
        result=subprocess.run([str(CLI),'--install-extension',vsix,'--force'],capture_output=True,text=True,timeout=45)
        if result.returncode:raise RuntimeError('TRAE extension install failed: '+result.stderr+result.stdout)
        observed=installed_extensions()
        if observed.get(EXTENSION_ID)!=extension_version():raise RuntimeError('Installed TRAE extension version was not verified')
    except Exception:
        if previous is None:config.unlink(missing_ok=True)
        else:config.write_bytes(previous)
        raise
    return {'extension':EXTENSION_ID,'version':extension_version(),'vsix':vsix,'installed':True,
            'activation_verified':False,'window_reloaded':False,'cli_output':result.stdout.strip()}


def uninstall(data):
    observed=installed_extensions()
    if EXTENSION_ID not in observed:return {'extension':EXTENSION_ID,'absent':True,'removed':False}
    result=subprocess.run([str(CLI),'--uninstall-extension',EXTENSION_ID],capture_output=True,text=True,timeout=45)
    if result.returncode:raise RuntimeError('TRAE own extension uninstall failed: '+result.stderr[:300])
    if EXTENSION_ID in installed_extensions():raise RuntimeError('TRAE own extension removal was not verified')
    return {'extension':EXTENSION_ID,'removed':True,'data_preserved':str(Path(data)),'window_reloaded':False}
