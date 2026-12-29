"""Export local Tower team roles and presets as the repository's default catalog."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / 'tatai' / 'core' / 'default_team_catalog.json'
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tatai.core.teams import validate_role_spec, validate_team_config


SCHEMA_VERSION = 1
DB_NAME = 'teams.sqlite3'
GROUPS = ('roles', 'presets')
PRESET_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
PATH_COMPONENT = re.compile(r'[\w-]{1,64}')
SENSITIVE_RULES = tuple(
    (label, re.compile(pattern, re.IGNORECASE), replacement)
    for label, pattern, replacement in (
        ('dora-cloud-device', r'dora-cloud-device', None),
        ('Dora', r'(?<![a-z0-9_])dora(?![a-z0-9_]|-cloud-device)', None),
        ('bytedcli', r'bytedcli', None),
        ('bytedance', r'bytedance', None),
        ('douyin', r'douyin', None),
        ('抖音', r'抖音', None),
        ('larkoffice', r'larkoffice', None),
        ('@bytedance.com', r'@bytedance\.com', None),
        ('本机用户绝对路径', r'/Users/|/home/|C:\\Users\\', None),
        ('sk- 密钥', r'sk-[a-z0-9]{16,}', 'sk-…'),
        ('ghp_ Token', r'ghp_[a-z0-9]{20,}', 'ghp_…'),
        ('Slack Token', r'xox[baprs]-', 'xox…'),
        ('cli_ Token', r'cli_[0-9a-f]{12,}', 'cli_…'),
        ('私钥', r'-----BEGIN [A-Z ]*PRIVATE KEY-----', None),
    )
)


class CatalogError(ValueError):
    """The source or target cannot be used as a default catalog."""


def read_json(text):
    def unique_keys(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise CatalogError('JSON 对象含重复字段')
        return obj

    def reject_constant(_):
        raise CatalogError('JSON 含非有限数字')

    return json.loads(text, object_pairs_hook=unique_keys, parse_constant=reject_constant)


def path_text_is_safe(value):
    return not any(pattern.search(value) for _, pattern, _ in SENSITIVE_RULES)


def item_path(path, index, item):
    item_id = item.get('id') if isinstance(item, dict) else None
    if (isinstance(item_id, str) and PATH_COMPONENT.fullmatch(item_id)
            and path_text_is_safe(item_id)):
        return f'{path}[{item_id}]'
    return f'{path}[{index}]'


def find_sensitive_findings(catalog):
    """Return (field path, rule, excerpt) for each match in roles and presets."""
    findings = []

    def visit(value, path):
        if isinstance(value, str):
            for label, pattern, replacement in SENSITIVE_RULES:
                for match in pattern.finditer(value):
                    findings.append((path, label, replacement or match.group()))
        elif isinstance(value, dict):
            for key, child in value.items():
                if not path_text_is_safe(key):
                    component = '[字段名已隐藏]'
                elif PATH_COMPONENT.fullmatch(key):
                    component = f'.{key}'
                else:
                    component = f'[{json.dumps(key, ensure_ascii=False)}]'
                visit(child, f'{path}{component}')
        elif isinstance(value, list):
            for idx, child in enumerate(value):
                visit(child, item_path(path, idx, child))

    for group in GROUPS:
        visit(catalog.get(group), group)
    return findings


def check_sensitive(catalog):
    findings = find_sensitive_findings(catalog)
    if findings:
        raise CatalogError('\n'.join(
            f'敏感信息 {path}（{rule}） {excerpt}'
            for path, rule, excerpt in findings
        ))


def validate_catalog(raw):
    if (not isinstance(raw, dict) or type(raw.get('schema_version')) is not int
            or raw['schema_version'] != SCHEMA_VERSION):
        raise CatalogError('目录必须为 schema_version=1 的 JSON 对象')
    for group in GROUPS:
        if not isinstance(raw.get(group), list) or not raw[group]:
            raise CatalogError(f'{group} 必须为非空数组')
    check_sensitive(raw)

    clean = {'schema_version': SCHEMA_VERSION}
    for group, validator in (('roles', validate_role_spec), ('presets', validate_team_config)):
        clean[group] = []
        seen_ids = set()
        for index, item in enumerate(raw[group]):
            location = item_path(group, index, item)
            # Prevent the team validator's random ID fallback from changing repeated exports.
            if group == 'presets' and isinstance(item, dict):
                preset_id = str(item.get('id') or item.get('preset_id') or '').strip()
                if not PRESET_ID.fullmatch(preset_id):
                    raise CatalogError(f'{location} 缺少合法的编队 ID')
            try:
                normalized = validator(item)
            except (TypeError, ValueError, OverflowError) as exc:
                raise CatalogError(f'{location} 配置无效（{exc}）') from exc
            item_id = normalized['id']
            if item_id in seen_ids:
                raise CatalogError(f'{location} 的 ID 重复')
            seen_ids.add(item_id)
            clean[group].append(normalized)

    check_sensitive(clean)
    return clean


def database_rows(path):
    """Read both tables from one transaction without writing runtime data."""
    uri = path.as_uri() + '?mode=ro'
    wal = path.with_name(path.name + '-wal')
    shm = path.with_name(path.name + '-shm')

    def read(snapshot_uri):
        with closing(sqlite3.connect(snapshot_uri, uri=True, timeout=1)) as conn:
            no_ckpt = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
            if no_ckpt is not None and hasattr(conn, 'setconfig'):
                try:
                    conn.setconfig(no_ckpt, True)
                except sqlite3.Error:
                    pass
            conn.execute('BEGIN')
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('team_roles', 'team_presets')"
            )}
            return {
                group: conn.execute(
                    f'SELECT {id_column}, spec_json FROM {table} ORDER BY sort_order, rowid'
                ).fetchall() if table in tables else []
                for group, table, id_column in (
                    ('roles', 'team_roles', 'role_id'),
                    ('presets', 'team_presets', 'preset_id'),
                )
            }

    def has_wal_data():
        try:
            return wal.stat().st_size > 0
        except FileNotFoundError:
            return False

    def read_immutable():
        before = path.stat()
        if has_wal_data():
            raise CatalogError('WAL 尚有数据，无法安全回退到 immutable 读取')
        rows = read(uri + '&immutable=1')
        after = path.stat()
        if (before.st_mtime_ns, before.st_size, before.st_ino) != (
            after.st_mtime_ns, after.st_size, after.st_ino
        ) or has_wal_data():
            raise CatalogError('数据库在读取期间发生变化，请重试')
        return rows

    with path.open('rb') as source:
        wal_mode = source.read(20)[18:20] == b'\x02\x02'
    # SQLite may create sidecars even with mode=ro. A WAL database without both
    # files can only be read as immutable when all commits are in the main file.
    if wal_mode and not (wal.is_file() and shm.is_file()):
        return read_immutable()
    try:
        return read(uri + '&readonly_shm=1')
    except sqlite3.OperationalError as exc:
        if not any(message in str(exc).lower() for message in (
            'locked', 'busy', 'unable to open', 'disk i/o', 'readonly', 'read-only',
        )):
            raise
        return read_immutable()


def source_database(explicit):
    if explicit is not None:
        candidates = (explicit.expanduser(),)
    else:
        home = Path.home()
        support = home / 'Library' / 'Application Support'
        candidates = (
            support / 'Tower' / DB_NAME,
            support / 'Tatai' / DB_NAME,
            home / '.codex' / 'session-board-ui' / DB_NAME,
        )
    for candidate in candidates:
        if explicit is None and not candidate.is_file():
            continue
        path = candidate.resolve(strict=True)
        try:
            rows = database_rows(path)
        except (OSError, sqlite3.Error, CatalogError) as exc:
            raise CatalogError(f'无法读取数据库 {path}（{exc}）') from exc
        if explicit is not None or any(rows.values()):
            return path, rows
    raise CatalogError(f'未发现包含角色或编队的 {DB_NAME}，可用 --db 或 --data-dir 指定')


def catalog_from_rows(rows):
    raw = {'schema_version': SCHEMA_VERSION}
    for group in GROUPS:
        raw[group] = []
        for index, (item_id, spec_json) in enumerate(rows[group]):
            try:
                item = read_json(spec_json)
            except (TypeError, ValueError) as exc:
                raise CatalogError(f'{group}[{index}] 的数据库配置不是有效 JSON（{exc}）') from exc
            if isinstance(item, dict) and not item.get('id'):
                legacy_preset_id = item.get('preset_id') if group == 'presets' else None
                item['id'] = legacy_preset_id or item_id
            raw[group].append(item)
    return validate_catalog(raw)


def assert_separate_output(out, source):
    resolved_out = out.resolve()
    for suffix in ('', '-wal', '-shm', '-journal'):
        runtime_file = source.with_name(source.name + suffix)
        if resolved_out == runtime_file or (out.exists() and runtime_file.exists()
                                            and out.samefile(runtime_file)):
            raise CatalogError('--out 不能指向源数据库或其辅助文件')


def atomic_write(path, payload):
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='wb', dir=path.parent, prefix=f'.{path.name}.', delete=False) as file:
            temporary = Path(file.name)
            file.write(payload)
            file.flush()
            os.fchmod(file.fileno(), mode)
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='同步 Tower 本机编排到仓库默认目录')
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--db', type=Path, help='源 teams.sqlite3 路径')
    source.add_argument('--data-dir', type=Path, help='包含 teams.sqlite3 的运行数据目录')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT, help='目标 JSON 路径')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true', help='仅校验并预览变更')
    action.add_argument('--check', action='store_true', help='检查目标与导出结果是否完全一致')
    action.add_argument('--check-catalog', action='store_true', help='仅校验目标 JSON')
    args = parser.parse_args(argv)
    out = args.out.expanduser()
    try:
        if args.check_catalog:
            catalog = validate_catalog(read_json(out.read_text(encoding='utf-8')))
            status = '目录校验通过'
        else:
            explicit = args.data_dir / DB_NAME if args.data_dir else args.db
            db_path, rows = source_database(explicit)
            catalog = catalog_from_rows(rows)
            assert_separate_output(out, db_path)
            payload = (json.dumps(catalog, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            try:
                current = out.read_bytes()
            except FileNotFoundError:
                current = None
            if args.check and current != payload:
                raise CatalogError(f'{out} 与数据库导出结果不一致')
            if current == payload:
                status = '内容一致'
            elif args.dry_run:
                status = '预览：将创建' if current is None else '预览：将更新'
            else:
                atomic_write(out, payload)
                status = '已写入'
        print(f'{status} {out}（角色 {len(catalog["roles"])} 个，编队 {len(catalog["presets"])} 个）')
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'同步目录失败\n{exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
