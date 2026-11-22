"""Identify the code snapshot loaded by a resident board process."""

import hashlib
import os
from pathlib import Path
import sys


BUILD_DIRECTORIES = ('scripts', 'assets', 'tatai')


def build_version(root):
    """Hash executable code, generation rules and UI assets, excluding caches."""
    root = Path(root).resolve()
    digest = hashlib.sha256()
    for directory in BUILD_DIRECTORIES:
        for path in sorted((root / directory).rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc':
                continue
            relative = path.relative_to(root).as_posix().encode()
            content = path.read_bytes()
            digest.update(len(relative).to_bytes(8, 'big'))
            digest.update(relative)
            digest.update(len(content).to_bytes(8, 'big'))
            digest.update(content)
    return digest.hexdigest()


def capture_runtime(root):
    """Call once before local imports; health must retain this startup identity."""
    root = Path(root).resolve()
    return {'version': build_version(root), 'root': str(root),
            'pid': os.getpid(), 'python': sys.executable}
