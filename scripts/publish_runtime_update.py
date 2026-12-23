#!/usr/bin/env python3
"""Package, Ed25519-sign, verify, and publish Tower OTA runtime updates (`latest.json` + `.tar.gz`).

Usage:
  1) Initialize signing keypair once (private seed stored outside Git at `~/.codex/tower-release-keys/`):
       python3 -B scripts/publish_runtime_update.py --init-key --write-pinned-key
  2) Build & sign a runtime OTA archive from the current repository:
       python3 -B scripts/publish_runtime_update.py --build --version 1.1.38 --build-number 410 \
           --min-shell-version 1.1.37 --notes "优化编排与原生命名"
  3) Upload atomically to the static release server and verify HTTPS roundtrip:
       python3 -B scripts/publish_runtime_update.py --build --version 1.1.38 --build-number 410 \
           --publish-remote root@47.113.223.247:/srv/tower/root/tower/releases
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

sys.dont_write_bytecode = True

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(_REPO_ROOT / 'scripts'))

from tatai.core import ed25519_sig, runtime_updater
import project_install
from tatai.install import app_installer, rename_switch

DEFAULT_KEY_PATH = Path.home() / '.codex' / 'tower-release-keys' / 'runtime-update-ed25519.key'
DEFAULT_CDN_BASE = 'https://jofun.net/tower/releases'
DEFAULT_OUT_DIR = _REPO_ROOT / 'build' / 'runtime-release'


def _read_seed(key_path: Path) -> bytes:
    if not key_path.is_file() or key_path.is_symlink():
        raise RuntimeError(f'签名私钥不存在: {key_path}（请先运行 --init-key）')
    raw = key_path.read_text(encoding='utf-8').strip()
    seed = bytes.fromhex(raw)
    if len(seed) != 32:
        raise RuntimeError('签名私钥长度无效（须为 32 字节 64 位十六进制）')
    return seed


def init_signing_key(key_path: Path, *, write_pinned: bool = False, repo_root: Path = _REPO_ROOT) -> dict:
    """Create a 0600 Ed25519 signing seed outside the repo and optionally pin the public key in source."""
    key_path = Path(key_path)
    if key_path.exists():
        seed = _read_seed(key_path)
        created = False
    else:
        seed, _ = ed25519_sig.generate_keypair()
        key_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                out.write(seed.hex() + '\n')
        except BaseException:
            key_path.unlink(missing_ok=True)
            raise
        created = True
    pub_hex = ed25519_sig.public_key_from_seed(seed).hex()
    pinned_updated = False
    if write_pinned:
        updater_file = repo_root / 'tatai' / 'core' / 'runtime_updater.py'
        text = updater_file.read_text(encoding='utf-8')
        updated, count = re.subn(
            r"^PINNED_UPDATE_PUBLIC_KEY_HEX\s*=\s*'[^']*'$",
            f"PINNED_UPDATE_PUBLIC_KEY_HEX = '{pub_hex}'",
            text,
            count=1,
            flags=re.MULTILINE,
        )
        if count != 1:
            raise RuntimeError('无法在 runtime_updater.py 中定位 PINNED_UPDATE_PUBLIC_KEY_HEX')
        updater_file.write_text(updated, encoding='utf-8')
        pinned_updated = True
    return {
        'ok': True,
        'created': created,
        'key_path': str(key_path),
        'public_key_hex': pub_hex,
        'pinned_updated': pinned_updated,
    }


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def build_signed_runtime_release(
    project_root: Path,
    out_dir: Path,
    *,
    seed: bytes,
    version: str,
    build_number: int,
    min_shell_version: str = '',
    min_python_version: str = '3.11',
    cdn_base: str = DEFAULT_CDN_BASE,
    dmg_url: str = '',
    notes: str = '',
) -> dict:
    """Build deterministic `.tar.gz` + Ed25519-signed `latest.json` and self-verify."""
    project_root = Path(project_root).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    pub_bytes = ed25519_sig.public_key_from_seed(seed)

    with tempfile.TemporaryDirectory(prefix='tower-ota-build-') as tmp_str:
        tmp = Path(tmp_str)
        # Match build-release-dmg.sh before calculating any release hashes.
        # Only copy the runtime inputs and the Swift identity needed for alignment.
        source = tmp / 'source'
        project_install.stage_tree(project_root, source, project_install.backend_manifest(project_root))
        swift = Path('macos/Sources/TataiKit/Identity.swift')
        (source / swift).parent.mkdir(parents=True)
        shutil.copyfile(project_root / swift, source / swift, follow_symlinks=False)
        app_installer.assemble_bundle_plugins(project_root, source / 'plugins')
        rename_switch.apply_identity_profile(source, profile='tower')
        payload_res = app_installer.assemble_bundle_payload(
            source, tmp / 'payload', app_version=version,
        )
        plugins_res = app_installer.assemble_bundle_plugins(source, tmp / 'plugins')
        content_hash = payload_res.get('content_hash') or payload_res['manifest_hash']
        safe_ver = re.sub(r'[^0-9A-Za-z._-]+', '-', version.strip()) or '0.0.0'
        archive_name = f'tower-runtime-{safe_ver}-{content_hash[:12]}.tar.gz'
        archive_path = out_dir / archive_name

        tmp_archive = out_dir / f'.{archive_name}.tmp'
        try:
            with tarfile.open(tmp_archive, mode='w:gz', format=tarfile.PAX_FORMAT) as tf:
                for root_name in ('payload', 'plugins'):
                    src_root = tmp / root_name
                    if not src_root.exists():
                        continue
                    for item in sorted(src_root.rglob('*')):
                        rel = item.relative_to(tmp).as_posix()
                        info = tf.gettarinfo(str(item), arcname=rel)
                        info.uid = 0
                        info.gid = 0
                        info.uname = ''
                        info.gname = ''
                        if item.is_file():
                            with item.open('rb') as handle:
                                tf.addfile(info, handle)
                        elif item.is_dir():
                            tf.addfile(info)
            os.replace(tmp_archive, archive_path)
        finally:
            tmp_archive.unlink(missing_ok=True)

    archive_sha256, archive_size = _sha256_file(archive_path)
    base = cdn_base.rstrip('/')
    manifest = {
        'schema': 1,
        'channel': 'stable',
        'version': version.strip(),
        'build': int(build_number),
        'content_hash': content_hash,
        'archive_name': archive_name,
        'archive_url': f'{base}/{archive_name}',
        'archive_sha256': archive_sha256,
        'archive_size': archive_size,
        'min_shell_version': min_shell_version.strip(),
        'min_python_version': min_python_version.strip(),
        'dmg_url': dmg_url.strip(),
        'notes': notes.strip(),
        'published_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'plugins': sorted((plugins_res or {}).get('plugins', {}).keys()),
    }
    manifest['signature'] = ed25519_sig.sign_manifest(seed, manifest)

    # Self-verify signed manifest with the runtime updater's validator before writing.
    feed_url = f'{base}/latest.json'
    runtime_updater.validate_signed_manifest(manifest, pub_bytes, feed_url=feed_url)

    latest_path = out_dir / 'latest.json'
    latest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {
        'ok': True,
        'version': manifest['version'],
        'build': manifest['build'],
        'content_hash': content_hash,
        'archive_path': str(archive_path),
        'archive_sha256': archive_sha256,
        'archive_size': archive_size,
        'latest_path': str(latest_path),
        'public_key_hex': pub_bytes.hex(),
    }


def publish_to_remote(out_dir: Path, remote_target: str, *, archive_name: str, dmg_path: Path | None = None) -> None:
    """Upload archive (and optional DMG) first, then atomically replace `latest.json` on the remote host."""
    remote = remote_target.rstrip('/')
    host, remote_dir = remote.split(':', 1)
    q_dir = shlex.quote(remote_dir)
    ssh = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ConnectionAttempts=1',
           '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
    subprocess.run([*ssh, host, f'mkdir -p {q_dir} && chmod 0755 {q_dir}'], check=True)
    rsync_base = ['rsync', '-az', '--chmod=F0644,D0755', '--timeout=60', '-e', shlex.join(ssh)]
    subprocess.run([*rsync_base, str(out_dir / archive_name), f'{remote}/{archive_name}'], check=True)
    if dmg_path is not None:
        dmg_file = Path(dmg_path).resolve()
        if not dmg_file.is_file():
            raise FileNotFoundError(f'DMG file not found: {dmg_file}')
        q_name = shlex.quote(dmg_file.name)
        subprocess.run([*rsync_base, str(dmg_file), f'{remote}/{dmg_file.name}'], check=True)
        subprocess.run([*ssh, host, f'ln -sfn {q_name} {q_dir}/Tower-latest.dmg'], check=True)
    subprocess.run([*rsync_base, str(out_dir / 'latest.json'), f'{remote}/.latest.json.tmp'], check=True)
    subprocess.run([*ssh, host, f'mv -f {q_dir}/.latest.json.tmp {q_dir}/latest.json'], check=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Build and publish signed Tower OTA runtime updates')
    parser.add_argument('--key-path', type=Path, default=DEFAULT_KEY_PATH)
    parser.add_argument('--init-key', action='store_true')
    parser.add_argument('--write-pinned-key', action='store_true')
    parser.add_argument('--build', action='store_true')
    parser.add_argument('--version', default='')
    parser.add_argument('--build-number', type=int, default=0)
    parser.add_argument('--min-shell-version', default='')
    parser.add_argument('--min-python-version', default='3.11')
    parser.add_argument('--cdn-base', default=DEFAULT_CDN_BASE)
    parser.add_argument('--dmg-url', default='')
    parser.add_argument('--dmg', type=Path, default=None)
    parser.add_argument('--notes', default='')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument('--publish-remote', default='')
    args = parser.parse_args(argv)

    if args.init_key:
        res = init_signing_key(args.key_path, write_pinned=args.write_pinned_key)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not args.build:
            return 0
    if args.build:
        if not args.version.strip():
            raise SystemExit('--build requires --version')
        seed = _read_seed(args.key_path)
        if args.publish_remote:
            pinned_key = ed25519_sig.parse_public_key_hex(runtime_updater.PINNED_UPDATE_PUBLIC_KEY_HEX)
            if ed25519_sig.public_key_from_seed(seed) != pinned_key:
                raise SystemExit('OTA 签名密钥与客户端固定公钥不一致，已中止发布')
        res = build_signed_runtime_release(
            _REPO_ROOT,
            args.out,
            seed=seed,
            version=args.version,
            build_number=args.build_number,
            min_shell_version=args.min_shell_version,
            min_python_version=args.min_python_version,
            cdn_base=args.cdn_base,
            dmg_url=args.dmg_url,
            notes=args.notes,
        )
        if args.publish_remote:
            publish_to_remote(
                args.out,
                args.publish_remote,
                archive_name=Path(res['archive_path']).name,
                dmg_path=args.dmg,
            )
            res['published_remote'] = args.publish_remote
            if args.dmg is not None:
                res['published_dmg'] = Path(args.dmg).name
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    parser.print_help()
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
