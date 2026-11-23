#!/usr/bin/env python3
"""CLI wrapper for M4-7 rename switch (SessionBoard -> 塔台 / Tatai), data migration, and rollback.

Safety guard:
- `switch-identity` refuses to mutate the checkout that owns this script unless
  `--allow-current-repo` is passed explicitly, preventing accidental switches during development.
- `migrate-data` never deletes the legacy data directory and always writes a rollback manifest.
"""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tatai.install.rename_switch import (  # noqa: E402
    RenameSwitchError,
    TATAI_TARGET_IDENTITY,
    apply_identity_profile,
    migrate_user_data_to_tatai,
    rollback_user_data_to_legacy,
    verify_identity_alignment,
)


def _emit(payload, stream=None):
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=stream or sys.stdout)


def build_parser():
    parser = argparse.ArgumentParser(
        description='塔台（Tatai）M4-7 改名切换、用户数据目录迁移与无损回滚工具'
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_inspect = sub.add_parser('inspect-identity', help='检查指定仓库中 Python 与 Swift 标识是否一致')
    p_inspect.add_argument('--repo', type=Path, default=REPO, help='目标仓库路径（默认当前仓库）')
    p_inspect.add_argument('--expect', choices=('tower', 'tatai', 'legacy'), default=None, help='可选：断言处于指定配置')

    p_switch = sub.add_parser('switch-identity', help='在目标仓库副本上切换 tatai/identity.py 与 Identity.swift 标识')
    p_switch.add_argument('--repo', type=Path, required=True, help='目标仓库路径（推荐先在临时副本上演练）')
    p_switch.add_argument('--profile', choices=('tower', 'tatai', 'legacy'), required=True, help='目标标识集')
    p_switch.add_argument('--no-plugins', action='store_true', help='仅切换 Python/Swift，不改写 plugins/ 钩子默认路径')
    p_switch.add_argument('--dry-run', action='store_true', help='仅预览改动文件，不写磁盘')
    p_switch.add_argument(
        '--allow-current-repo',
        action='store_true',
        help='显式确认允许修改当前脚本所在仓库（D2 保护：默认禁止）',
    )

    p_migrate = sub.add_parser('migrate-data', help='将旧数据目录原子迁移到塔台正式目录（保留旧目录不删除）')
    p_migrate.add_argument('--old-data-dir', type=Path, required=True, help='旧数据目录路径（如 ~/.codex/session-board-ui）')
    p_migrate.add_argument('--new-data-dir', type=Path, required=True, help='新数据目录路径（如 ~/Library/Application Support/Tatai）')
    p_migrate.add_argument('--home', type=Path, default=None, help='用户主目录（用于备份/卸除旧 LaunchAgents）')
    p_migrate.add_argument('--remove-legacy-launchagents', action='store_true', help='卸除并备份旧的 session-board LaunchAgents')
    p_migrate.add_argument('--dry-run', action='store_true', help='仅检查前置条件并列出待迁移清单，不写磁盘')
    p_migrate.add_argument('--force', action='store_true', help='允许迁入非空目标目录')

    p_rb = sub.add_parser('rollback-data', help='按迁移清单无损回滚到旧数据目录')
    p_rb.add_argument('--new-data-dir', type=Path, required=True, help='已迁移的新数据目录路径')
    p_rb.add_argument('--report-dir', type=Path, default=None, help='指定迁移报告目录（默认取最新一次）')
    p_rb.add_argument('--home', type=Path, default=None, help='用户主目录（用于恢复旧 LaunchAgents）')

    sub.add_parser('show-target-identity', help='打印塔台正式版标识常量表 TATAI_TARGET_IDENTITY')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == 'inspect-identity':
            result = verify_identity_alignment(args.repo, expected_profile=args.expect)
        elif args.command == 'switch-identity':
            target_repo = args.repo.resolve()
            if target_repo == REPO.resolve() and not args.dry_run and not args.allow_current_repo:
                raise RenameSwitchError(
                    'D2 安全保护：默认禁止直接改写当前开发仓库。请先复制到临时目录演练，或在正式切换窗口显式追加 --allow-current-repo。'
                )
            result = apply_identity_profile(
                target_repo,
                profile=args.profile,
                dry_run=args.dry_run,
                include_plugins=not args.no_plugins,
            )
        elif args.command == 'migrate-data':
            result = migrate_user_data_to_tatai(
                args.old_data_dir,
                args.new_data_dir,
                home=args.home,
                remove_legacy_launchagents=args.remove_legacy_launchagents,
                dry_run=args.dry_run,
                force=args.force,
            )
        elif args.command == 'rollback-data':
            result = rollback_user_data_to_legacy(
                args.new_data_dir,
                report_dir=args.report_dir,
                home=args.home,
            )
        elif args.command == 'show-target-identity':
            result = {'ok': True, 'identity': TATAI_TARGET_IDENTITY}
        else:
            parser.error('Unknown command')
            return 2
        _emit(result)
        return 0
    except (RenameSwitchError, OSError, ValueError) as exc:
        _emit({'ok': False, 'error': str(exc)}, stream=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
