"""Install and manage a browser skin in this machine's board data directory."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(1, str(ROOT))

from tatai import paths
from tatai.web import local_skins


def _owned_directory(path, *, private=False):
    path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise ValueError(f'目录必须归当前用户所有：{path}')
        if private:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _atomic_write(path, body):
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _skin_url(name):
    return f'http://127.0.0.1:{paths.PORT}/skin/{name}'


def _write_default(data_dir, name, apply_on_root):
    config = {'default_skin': name, 'default_open_skin_url': True, 'apply_on_root': apply_on_root}
    _atomic_write(data_dir / local_skins.CONFIG_FILE, (json.dumps(config, indent=2) + '\n').encode('utf-8'))


def _source_assets(source):
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f'皮肤源必须是实际目录：{source}')
    files = {}
    for entry in source.iterdir():
        if entry.is_symlink():
            raise ValueError(f'皮肤源目录包含符号链接：{entry.name}')
        if entry.name in local_skins.ASSET_TYPES:
            body = local_skins.read_utf8_file(source, (entry.name,), local_skins.MAX_ASSET_BYTES)
            if body is None:
                raise ValueError(f'无法读取皮肤文件：{entry.name}。文件须归当前用户所有，采用 UTF-8 编码，且不超过 512 KiB')
            files[entry.name] = body
    if not files:
        raise ValueError('皮肤源目录须包含 skin.css 或 skin.js')
    return files


def _install(source, data_dir, name, *, make_default, apply_on_root):
    files = _source_assets(source)
    data_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _owned_directory(data_dir)
    skin_root = data_dir / local_skins.SKINS_DIR
    _owned_directory(skin_root, private=True)
    destination = skin_root / name
    _owned_directory(destination, private=True)
    for filename, body in files.items():
        _atomic_write(destination / filename, body)
    # Remove a retired optional asset when reinstalling the same pack.
    for filename in local_skins.ASSET_TYPES.keys() - files.keys():
        (destination / filename).unlink(missing_ok=True)
    if make_default:
        _write_default(data_dir, name, apply_on_root)


def _status(data_dir):
    root = data_dir / local_skins.SKINS_DIR
    installed = []
    if root.is_dir() and not root.is_symlink():
        installed = sorted(path.name for path in root.iterdir() if local_skins.skin_exists(path.name, data_dir))
    config = local_skins.load_local_ui_config(data_dir)
    return {**config, 'installed_skins': installed, 'default_open_path': local_skins.default_open_path(data_dir)}


def main(argv=None):
    parser = argparse.ArgumentParser(description='管理 Tower 本机浏览器皮肤')
    commands = parser.add_subparsers(dest='command', required=True)
    install = commands.add_parser('install', help='安装皮肤包')
    install.add_argument('src_dir', type=Path)
    install.add_argument('--name')
    install.add_argument('--default', action='store_true')
    install.add_argument('--no-apply-on-root', dest='apply_on_root', action='store_false')
    enable = commands.add_parser('enable', help='启用已安装皮肤')
    enable.add_argument('name')
    enable.add_argument('--apply-on-root', action=argparse.BooleanOptionalAction, default=True)
    disable = commands.add_parser('disable', help='关闭默认皮肤')
    status = commands.add_parser('status', help='查看本机皮肤配置')
    for command in (install, enable, disable, status):
        command.add_argument('--data-dir', type=Path, default=paths.DATA_DIR)
    args = parser.parse_args(argv)

    data_dir = args.data_dir.expanduser()
    try:
        if args.command in {'install', 'enable'}:
            name = args.name
            if args.command == 'install' and name is None:
                name = args.src_dir.name
            if not local_skins.valid_skin_name(name):
                raise ValueError('皮肤名须以小写字母或数字开头，后续可含小写字母、数字、连字符或下划线，最多 40 个字符')
            if args.command == 'install':
                _install(args.src_dir, data_dir, name, make_default=args.default, apply_on_root=args.apply_on_root)
            else:
                if not local_skins.skin_exists(name, data_dir):
                    raise ValueError(f'找不到可读取的已安装皮肤：{name}')
                _owned_directory(data_dir)
                _write_default(data_dir, name, args.apply_on_root)
            print(_skin_url(name))
        elif args.command == 'disable':
            if data_dir.is_symlink():
                raise ValueError(f'数据目录不能是符号链接：{data_dir}')
            (data_dir / local_skins.CONFIG_FILE).unlink(missing_ok=True)
        else:
            print(json.dumps(_status(data_dir), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
