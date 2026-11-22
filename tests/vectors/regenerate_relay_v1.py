"""Regenerate tests/vectors/relay_v1.json (needs the dev dependencies: .venv/bin/python tests/vectors/regenerate_relay_v1.py).

Pass --check to only verify that the committed file is up to date.
"""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tatai.remote.testvectors import build_vectors  # noqa: E402

TARGET = Path(__file__).resolve().parent / 'relay_v1.json'


def render():
    return json.dumps(build_vectors(), indent=2, ensure_ascii=False) + '\n'


def main(argv):
    text = render()
    if '--check' in argv:
        if TARGET.read_text(encoding='utf-8') != text:
            print('relay_v1.json is out of date; run without --check to regenerate', file=sys.stderr)
            return 1
        print('relay_v1.json is up to date')
        return 0
    TARGET.write_text(text, encoding='utf-8')
    print('wrote', TARGET.relative_to(ROOT))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
