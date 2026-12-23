"""Require the repository's isolated environment when importing the test package."""

import os

if not (os.environ.get('TATAI_TEST_GUARD_LOG') or '').strip():
    raise RuntimeError(
        'Do not run unittest or pytest outside Tower test isolation. Tests can access the real HOME, '
        'launch real codex/claude/agy processes, and pollute the local board. '
        'Use make test-py T="tests.<module>" or python3 tests/harness/isolate.py py <selector>.'
    )
