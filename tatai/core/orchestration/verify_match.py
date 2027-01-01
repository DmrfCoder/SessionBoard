"""Conservative lexical equivalence for explicit test invocations; never execute."""
import os
import posixpath
import shlex
from collections import Counter


_REDUNDANT = {'-B', '-u', '-v', '--verbose'}
_VALUES = {'-k', '--keyword', '-m', '--markexpr', '-t', '--grep', '-run', '-skip',
           '--maxfail', '--ignore', '--deselect', '-count', '--config', '-c', '-j'}
_SAFE_EXTRA = {'--maxfail'}
_FILTERS = {'-k', '--keyword', '-m', '--markexpr', '-t', '--grep', '-run', '-skip',
            '--ignore', '--ignore-glob', '--deselect', '--lf', '--last-failed',
            '--ff', '--failed-first', '--sw', '--stepwise', '--testNamePattern',
            '--testPathPattern', '--testPathPatterns', '--exclude', '--shard'}


def _assignment(token):
    key, sep, _ = token.partition('=')
    return bool(sep and key and key.isascii() and (key[0].isalpha() or key[0] == '_')
                and all(c.isalnum() or c == '_' for c in key))


def _python(name):
    return name in ('python', 'python3') or (name.startswith('python3.')
                                            and name[8:].isascii() and name[8:].isdigit())


def _target(token, python=False):
    value = posixpath.normpath(token)
    if python and not value.startswith('/') and '::' not in value:
        value = value.removesuffix('.py').replace('/', '.')
    return value


def _arguments(tokens, python=False):
    targets, flags = [], []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == '--':
            targets.extend(_target(t, python) for t in tokens[index + 1:])
            break
        if not token.startswith('-'):
            targets.append(_target(token, python))
        elif not python or token not in _REDUNDANT:
            key = token.partition('=')[0]
            if key in _VALUES and '=' not in token:
                index += 1
                if index == len(tokens):
                    return None
                token += '=' + tokens[index]
            flags.append(token)
        index += 1
    return targets, flags


def _invocation(command):
    try:
        tokens = shlex.split(command)
    except (ValueError, TypeError):
        return None
    if not tokens or any(any(c in t for c in (';', '&', '|', '<', '>', '`', '$', '\n')) for t in tokens):
        return None
    if tokens[0] == 'env':
        tokens.pop(0)
    while tokens and _assignment(tokens[0]):
        tokens.pop(0)
    if not tokens:
        return None
    executable = os.path.basename(tokens.pop(0))
    if _python(executable):
        while tokens and tokens[0] in ('-B', '-u'):
            tokens.pop(0)
        if len(tokens) >= 2 and tokens[0] == '-m' and tokens[1] in ('unittest', 'pytest'):
            runner = tokens[1]
            tokens = tokens[2:]
        elif tokens and tokens[0].endswith('.py') and not tokens[0].startswith('-'):
            runner = 'wrapper:' + posixpath.normpath(tokens.pop(0))
        else:
            return None
        parsed = _arguments(tokens, True)
        return ('python', runner, *parsed) if parsed else None
    runner = tokens.pop(0) if tokens and not tokens[0].startswith('-') else ''
    parsed = _arguments(tokens)
    return (executable, runner, *parsed) if parsed else None


def equivalent_test_command(locked, executed):
    """Require unchanged runner family, target coverage and non-weakened flags."""
    left, right = _invocation(locked), _invocation(executed)
    if left is None or right is None:
        return False
    family, runner, targets, flags = left
    other, other_runner, actual_targets, actual_flags = right
    if family != other:
        return False
    if runner != other_runner:
        if family != 'python' or runner not in ('unittest', 'pytest') or not other_runner.startswith('wrapper:'):
            return False
        if not targets:
            return False
    if not targets:
        return runner == other_runner and actual_targets == targets and Counter(flags) == Counter(actual_flags)
    if Counter(targets) - Counter(actual_targets) or Counter(flags) - Counter(actual_flags):
        return False
    extras = list((Counter(actual_flags) - Counter(flags)).elements())
    # Unknown new flags can also be selectors: allow only explicitly non-narrowing ones.
    if any(flag.partition('=')[0] in _FILTERS or flag.partition('=')[0] not in _SAFE_EXTRA for flag in extras):
        return False
    return True
